import sys
from urllib import parse

import fastcat.lang as languages

#: The prefix every Wikipedia accepts for a category, whatever its own is.
ENGLISH_CATEGORY_PREFIX = 'Category:'


def normalize_language(lang):
    language_normalized = lang.lower().replace('_', '-')

    for l in languages.available_languages.values():
        if l.id == language_normalized:
            # ISO 639-1
            return l.id
        elif language_normalized in l.locales:
            # id and locale pair
            return l.id
        elif language_normalized == l.alternate:
            # ISO 639-2
            return l.id
        elif language_normalized == l.wikipedia_mapping:
            # DBpedia's code, which is not always the id: Ukrainian is 'ua'
            # in fastcat but 'uk' on DBpedia (and in ISO 639-1)
            return l.id

    return None


def supported_language_ids():
    return sorted(l.id for l in languages.available_languages.values())


def resolve_language(lang):
    """Normalise a language code, raising if fastcat does not support it.

    Unlike :func:`normalize_language`, which returns None for unknown input,
    this is meant for user-facing entry points, which must fail before an
    unknown language reaches the slot store or Redis.

    Raises:
        ValueError: ``lang`` is not a supported language in any of its forms.
    """
    normalized = normalize_language(lang)

    if normalized is None:
        raise ValueError(
            'Unsupported language {!r}. Supported languages: {}, or their '
            'ISO 639-2 codes and locales such as \'ger\' or \'pt-BR\'.'.format(
                lang, ', '.join(supported_language_ids())))

    return normalized


def get_wikipedia_mapping(normalized_lang):
    for l in languages.available_languages.values():
        if l.id == normalized_lang:
            return l.wikipedia_mapping


def normalize_category(name, language=None):
    """A category name in the form fastcat stores it, however it is written.

    Wikipedia, its URLs and the MediaWiki API write the same category in
    several ways: ``Category:Computer_programming``,
    ``Category%3AComputer_programming``, ``computer programming``. fastcat
    stores ``Computer programming``, so this:

    - percent-decodes the name
    - turns underscores into spaces, and runs of whitespace into one space
    - strips the category prefix, the language's own (``Kategorie:``) or
      the English ``Category:``, in any case
    - upper-cases the first letter, since Wikipedia does too

    Args:
        name (str): A category name.
        language (:obj:`str`, optional): The fastcat id of the name's
            language, whose own prefix is stripped too.
    """
    name = ' '.join(parse.unquote(name).replace('_', ' ').split())

    prefixes = [ENGLISH_CATEGORY_PREFIX] + [
        entry.category_prefix for entry in languages.available_languages.values()
        if entry.id == language]

    for prefix in prefixes:
        if name[:len(prefix)].casefold() == prefix.casefold():
            name = name[len(prefix):].lstrip()
            break

    return name[:1].upper() + name[1:]


def wants_progress_bar(progress_bar, stream=None):
    """Whether to draw a progress bar on ``stream`` (stderr by default).

    ``True`` and ``False`` decide it. ``None`` draws one where somebody is
    watching: on a terminal, or in a Jupyter notebook's output, but not in a
    log file or a pipe.
    """
    if progress_bar is not None:
        return bool(progress_bar)

    stream = sys.stderr if stream is None else stream

    if stream is None:
        # pythonw.exe, and other processes without a console
        return False

    if type(stream).__module__.startswith('ipykernel.'):
        # A notebook cell's output, which redraws on '\r' like a terminal
        return True

    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        # No isatty(), or a closed stream
        return False


def print_progress_bar(iteration, total, prefix='', suffix='', decimals=1, length=100, fill='#',
                       file=None):
    """Draw a progress bar on one line of ``file`` (stderr by default),
    redrawn on every call and ended once ``iteration`` reaches ``total``.

    Args:
        iteration (int): How far along.
        total (int): Where it ends.
        prefix (str): Text before the bar.
        suffix (str): Text after it.
        decimals (int): Decimals in the percentage.
        length (int): The bar's width, in characters.
        fill (str): What the done part is drawn with.
        file: The stream to draw on.
    """
    file = sys.stderr if file is None else file
    percent = ("{0:." + str(decimals) + "f}").format(100 * (iteration / float(total)))
    filled_length = int(length * iteration // total)
    bar = fill * filled_length + '-' * (length - filled_length)
    # Flushed for any stream that is not line-buffered, as stderr is
    print('\r%s |%s| %s%% %s' % (prefix, bar, percent, suffix), end='\r', file=file, flush=True)

    if iteration == total:
        print(file=file, flush=True)
