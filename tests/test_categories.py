"""End-to-end category lookups against a real Redis instance.

Marked ``integration``: each language downloads its SKOS dump from DBpedia and
loads it into Redis. Run with ``pytest --run-integration``.
"""

import pytest

from language_cases import LANGUAGE_CASES

pytestmark = pytest.mark.integration


def _case_id(case):
    return case.language


@pytest.mark.parametrize('case', LANGUAGE_CASES, ids=_case_id)
def test_language_is_loaded(loaded_fastcat, case):
    client = loaded_fastcat(case.language)
    assert client.is_loaded()


@pytest.mark.parametrize('case', LANGUAGE_CASES, ids=_case_id)
def test_broader(loaded_fastcat, case):
    client = loaded_fastcat(case.language)
    assert case.expected_broader in client.broader(case.broader_of)


@pytest.mark.parametrize('case', LANGUAGE_CASES, ids=_case_id)
def test_narrower(loaded_fastcat, case):
    client = loaded_fastcat(case.language)
    assert case.expected_narrower in client.narrower(case.narrower_of)


@pytest.mark.parametrize('case', LANGUAGE_CASES, ids=_case_id)
def test_current_language_is_resolvable(loaded_fastcat, case):
    client = loaded_fastcat(case.language)
    assert client.get_current_language() is not None


def _as_wikipedia_writes_it(case, name):
    """``name`` as a Wikipedia URL writes it: with the language's category
    prefix, underscores, percent-encoded, and a lower-case first letter."""
    from urllib import parse

    import fastcat.lang as lang

    prefix = next(entry.category_prefix for entry in lang.available_languages.values()
                  if entry.id == case.language)
    return parse.quote(prefix + name[:1].lower() + name[1:].replace(' ', '_'))


@pytest.mark.parametrize('case', LANGUAGE_CASES, ids=_case_id)
def test_names_as_wikipedia_writes_them(loaded_fastcat, case):
    # #36, against each language's real data
    client = loaded_fastcat(case.language)

    assert case.expected_broader in client.broader(_as_wikipedia_writes_it(case, case.broader_of))
    assert case.expected_narrower in client.narrower(
        _as_wikipedia_writes_it(case, case.narrower_of))
    assert client.exists(_as_wikipedia_writes_it(case, case.broader_of))
    assert 'Category:No such category in fastcat' not in client


@pytest.mark.parametrize('case', LANGUAGE_CASES, ids=_case_id)
def test_walks(loaded_fastcat, case):
    # #37: one level is what broader() and narrower() give
    client = loaded_fastcat(case.language)

    assert client.ancestors(case.broader_of, depth=1).get(case.expected_broader) == 1
    assert client.descendants(case.narrower_of, depth=1).get(case.expected_narrower) == 1
    assert client.path(case.broader_of, case.expected_broader) == [case.broader_of,
                                                                    case.expected_broader]
    assert client.path(case.expected_narrower, case.narrower_of) == [case.expected_narrower,
                                                                      case.narrower_of]


@pytest.mark.parametrize('case', LANGUAGE_CASES, ids=_case_id)
def test_command_line(loaded_fastcat, case, capsys):
    # #38, on the db fastcat's mapping gives the language
    from fastcat.cli import main

    loaded_fastcat(case.language)

    assert main(['broader', case.broader_of, '--lang', case.language]) == 0
    assert case.expected_broader in capsys.readouterr().out.splitlines()
    assert main(['narrower', _as_wikipedia_writes_it(case, case.narrower_of),
                 '--lang', case.language]) == 0
    assert case.expected_narrower in capsys.readouterr().out.splitlines()
