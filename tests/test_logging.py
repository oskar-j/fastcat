"""Offline checks that fastcat logs rather than prints (#34).

fastcat used to print on its own: "Loading aborted (language already exists)"
on every start of most apps, "Assigning redis id ..." for every new language,
and with ``verbose=2`` two lines for each of the ~3 million English relations.
It now logs to the ``fastcat`` logger and shows nothing unless the app sets
up logging. ``load()`` returns what it did instead, and draws its progress
bar on stderr, only where somebody is watching.
"""

import bz2
import io
import logging
import os
import pickle
import subprocess
import sys
from types import SimpleNamespace

import pytest

import fastcat
import fastcat.interface as interface
from fastcat.interface import FastCat, LoadResult
from fastcat.utils import wants_progress_bar

BROADER = 'http://www.w3.org/2004/02/skos/core#broader'
EN = 'http://dbpedia.org/resource/Category:'
DE = 'http://de.dbpedia.org/resource/Kategorie:'


class FakePipeline:

    def __init__(self, owner):
        self.owner = owner
        self.buffer = []

    def sadd(self, key, value):
        self.buffer.append((key, value))

    def execute(self):
        for key, value in self.buffer:
            self.owner.sets.setdefault(key, set()).add(value)
        self.buffer = []


class FakeRedis:
    """Just enough of a client on a given db for load() to use."""

    def __init__(self, db=0, flags=None):
        self.connection_pool = SimpleNamespace(connection_kwargs={'db': db})
        self.flags = dict(flags or {})
        self.sets = {}

    def get(self, key):
        return self.flags.get(key)

    def set(self, key, value):
        self.flags[key] = value

    def pipeline(self, transaction=True):
        return FakePipeline(self)


@pytest.fixture
def dump(tmp_path, monkeypatch):
    """Two English relations, and one with a German category in it."""
    path = tmp_path / 'en.nt.bz2'

    with bz2.open(path, 'wt', encoding='utf-8') as handle:
        handle.writelines([
            '# started 2017-03-14T08:38:43Z\n',
            '<{c}Computer_programming> <{b}> <{c}Software_engineering> .\n'.format(c=EN, b=BROADER),
            '<{c}Debugging> <{b}> <{c}Computer_programming> .\n'.format(c=EN, b=BROADER),
            '<{d}Berlin> <{b}> <{c}Computer_programming> .\n'.format(d=DE, c=EN, b=BROADER),
        ])

    monkeypatch.setattr(interface, 'skos_file_for', lambda language, engine: str(path))
    return str(path)


def _messages(caplog):
    return [record.getMessage() for record in caplog.records]


# --- load() -------------------------------------------------------------------

def test_a_load_prints_nothing_and_says_what_it_did(dump, capsys, caplog):
    with caplog.at_level(logging.INFO, logger='fastcat'):
        result = FastCat(db=FakeRedis(db=0)).load(language='en')

    assert result == LoadResult(language='en', engine='wiki-archive', db=0, skipped=False,
                                downloaded=False, relations=2)

    # Not even a progress bar, since stderr is not a terminal here
    assert capsys.readouterr() == ('', '')

    messages = _messages(caplog)
    assert messages[0] == 'Loading {} into Redis db 0'.format(dump)
    assert messages[1] == "Skipped 1 of 3 broader relations, with categories that are not 'en'"
    assert messages[2].startswith("Loaded 2 broader relations between 'en' categories in ")
    assert len(messages) == 3
    assert {record.name for record in caplog.records} == {'fastcat.interface'}


def test_a_loaded_language_is_skipped_without_a_word(isolated_store, capsys, caplog):
    client = FakeRedis(db=3, flags={'loaded-skos': b'1', 'loaded-engine': b'databus',
                                    'loaded-language': b'de'})

    with caplog.at_level(logging.INFO, logger='fastcat'):
        result = FastCat(db=client, language='de', engine='databus').load()

    assert result == LoadResult(language='de', engine='databus', db=3, skipped=True)
    assert result.relations is None
    assert capsys.readouterr() == ('', '')
    assert _messages(caplog) == ["'de' is already loaded in Redis db 3, from the 'databus' engine"]


def test_a_skipped_relation_is_logged_in_detail_at_debug_level(dump, caplog):
    with caplog.at_level(logging.DEBUG, logger='fastcat'):
        FastCat(db=FakeRedis()).load(language='en')

    assert "Skipped a relation with a category that is not 'en': {}Berlin".format(
        DE) in _messages(caplog)


def test_a_new_languages_db_is_logged_not_printed(isolated_store, capsys, caplog):
    with caplog.at_level(logging.INFO, logger='fastcat'):
        FastCat(language='de')

    assert capsys.readouterr() == ('', '')
    assert _messages(caplog) == ["Gave Redis db 1 to 'de', in {}".format(
        isolated_store.settings_file())]


def test_without_logging_set_up_nothing_is_shown(tmp_path):
    # Python prints a library's warnings to stderr unless it has a handler
    script = ('import logging, fastcat\n'
              'logging.getLogger("fastcat.engines").warning("not for the user")\n')
    environ = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, [
        os.path.dirname(os.path.dirname(fastcat.__file__)), os.environ.get('PYTHONPATH')])))

    result = subprocess.run([sys.executable, '-c', script], cwd=str(tmp_path), env=environ,
                            capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert (result.stdout, result.stderr) == ('', '')


# --- verbose, deprecated ------------------------------------------------------

@pytest.mark.parametrize('verbose, shown, hidden', [
    (True, ['Loading ', 'Skipped 1 of 3', 'Loaded 2'], ['Skipped a relation with']),
    (1, ['Loaded 2'], ['Skipped a relation with']),
    (3, ['Loaded 2', 'Skipped a relation with'], []),
    (False, [], ['Loaded 2']),
])
def test_verbose_still_prints_for_now_but_is_deprecated(dump, capsys, verbose, shown, hidden):
    logger = logging.getLogger('fastcat')
    handlers, level = list(logger.handlers), logger.level

    with pytest.warns(DeprecationWarning, match="verbose argument is deprecated.*'fastcat' logger"):
        assert FastCat(db=FakeRedis()).load(language='en', verbose=verbose).relations == 2

    out = capsys.readouterr().out
    assert all(text in out for text in shown), out
    assert not any(text in out for text in hidden), out

    # and the logger is left as it was
    assert (logger.handlers, logger.level) == (handlers, level)


def test_the_deprecation_points_at_the_caller(dump):
    with pytest.warns(DeprecationWarning) as caught:
        FastCat(db=FakeRedis()).load(language='en', verbose=True)

    assert caught[0].filename == __file__


# --- the progress bar ---------------------------------------------------------

class Terminal(io.StringIO):

    def isatty(self):
        return True


class NotebookStream(io.StringIO):
    pass


# What ipykernel puts in sys.stderr in a notebook, which is no tty
NotebookStream.__module__ = 'ipykernel.iostream'


def _closed():
    stream = io.StringIO()
    stream.close()
    return stream


@pytest.mark.parametrize('progress_bar, stream, expected', [
    (None, Terminal(), True),
    (None, io.StringIO(), False),
    (None, NotebookStream(), True),
    (None, _closed(), False),
    (None, object(), False),
    (True, io.StringIO(), True),
    (False, Terminal(), False),
], ids=['terminal', 'pipe-or-file', 'jupyter', 'closed', 'no-isatty', 'forced', 'turned-off'])
def test_the_bar_is_drawn_where_somebody_watches(progress_bar, stream, expected):
    assert wants_progress_bar(progress_bar, stream) is expected


def test_no_stderr_at_all_means_no_bar(monkeypatch):
    # pythonw.exe on Windows
    monkeypatch.setattr(sys, 'stderr', None)

    assert wants_progress_bar(None) is False


def test_the_bar_goes_to_a_terminals_stderr(dump, monkeypatch, capsys):
    terminal = Terminal()
    monkeypatch.setattr(sys, 'stderr', terminal)

    FastCat(db=FakeRedis()).load(language='en')

    assert terminal.getvalue().count('100.0%') == 1
    assert terminal.getvalue().endswith('\n')
    assert capsys.readouterr().out == ''


# --- the mapping --------------------------------------------------------------

def test_an_unreadable_mapping_is_named_in_the_error(isolated_store, capsys):
    with open(isolated_store.settings_file(), 'wb') as handle:
        handle.write(b'not a pickle')

    with pytest.raises(pickle.UnpicklingError) as excinfo:
        FastCat()

    assert excinfo.value.__notes__ == [
        'fastcat could not read its language -> Redis db mapping, {}.'.format(
            isolated_store.settings_file())]
    assert capsys.readouterr() == ('', '')
