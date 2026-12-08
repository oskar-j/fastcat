"""Offline checks on the ``fastcat`` command (#38).

The command talks to a fake Redis server here: ``cli._client`` is patched to
hand out its dbs, so the tests need neither Redis nor DBpedia.
"""

import bz2
import importlib
import logging
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import redis

import fastcat
import fastcat.cli as cli
import fastcat.interface as interface
import fastcat.store as store

from fakes import FakeServer

ENGLISH = [('Computer programming', 'Software engineering'),
           ('Computer programming', 'Software development'),
           ('Software development', 'Software engineering'),
           ('Debugging', 'Computer programming'),
           ('Software engineering', 'Computing')]

GERMAN = [('Berlin', 'Deutschland nach Bundesland'),
          ('Berlin', 'Europa nach Ort'),
          ('Architektur (Berlin)', 'Berlin')]


@pytest.fixture
def server(isolated_store, monkeypatch):
    """A fake Redis server with English loaded in db 0, as fastcat's
    mapping has it."""
    fake = FakeServer()
    fake.add(0, ENGLISH, language='en', engine='wiki-archive')
    monkeypatch.setattr(cli, '_client', fake.client)
    return fake


@pytest.fixture
def german(server):
    """German in db 1, which the mapping gives it."""
    assert store.save_settings('de') == 1
    return server.add(1, GERMAN, language='de', engine='wiki-archive')


def run(capsys, *argv):
    """Run the command; return its exit status, stdout and stderr."""
    status = cli.main(list(argv))
    out, err = capsys.readouterr()
    return status, out, err


# --- broader, narrower ----------------------------------------------------------

def test_broader_prints_one_name_per_line_sorted(server, capsys):
    assert run(capsys, 'broader', 'Computer programming') == (
        0, 'Software development\nSoftware engineering\n', '')


@pytest.mark.parametrize('name', ['Category:Computer_programming', 'computer programming'])
def test_names_can_be_written_as_wikipedia_writes_them(server, capsys, name):
    status, out, _ = run(capsys, 'narrower', name)

    assert (status, out) == (0, 'Debugging\n')


def test_another_language_is_looked_up_in_its_own_db(german, capsys):
    assert run(capsys, 'broader', 'Kategorie:Berlin', '--lang', 'ger') == (
        0, 'Deutschland nach Bundesland\nEuropa nach Ort\n', '')


def test_a_db_given_is_read_in_the_language_loaded_there(server, capsys):
    server.add(7, GERMAN, language='de')

    status, out, _ = run(capsys, 'narrower', 'Kategorie:Berlin', '--db', '7')

    assert (status, out) == (0, 'Architektur (Berlin)\n')


def test_a_category_at_the_top_has_nothing_above_it(server, capsys):
    assert run(capsys, 'broader', 'Computing') == (0, '', '')


def test_an_unknown_category_is_an_error(server, capsys):
    status, out, err = run(capsys, 'broader', 'No such category')

    assert (status, out) == (1, '')
    assert err == "fastcat: 'No such category' is not a category in Redis db 0 (en).\n"


def test_a_language_without_a_db_is_not_given_one(server, capsys):
    status, _, err = run(capsys, 'broader', 'Helsinki', '--lang', 'fi')

    assert status == 1
    assert 'Load it with: fastcat load fi' in err
    assert not os.path.exists(store.settings_file())


def test_a_language_that_is_not_loaded_says_how_to_load_it(server, capsys):
    store.save_settings('de')

    status, _, err = run(capsys, 'broader', 'Berlin', '--lang', 'de')

    assert status == 1
    assert err == "fastcat: 'de' is not loaded in Redis db 1. Load it with: fastcat load de\n"


def test_an_empty_db_given_says_how_to_fill_it(server, capsys):
    status, _, err = run(capsys, 'broader', 'Berlin', '--db', '9')

    assert status == 1
    assert 'nothing is loaded in Redis db 9' in err
    assert 'fastcat load LANGUAGE --db 9' in err


def test_another_db_for_a_language_is_named_in_the_hint(server, capsys):
    status, _, err = run(capsys, 'broader', 'Tallinn', '--lang', 'et', '--db', '9')

    assert status == 1
    assert 'Load it with: fastcat load et --db 9' in err


@pytest.mark.parametrize('argv, message', [
    (['broader', 'X', '--lang', 'xx'], "Unsupported language 'xx'"),
    (['broader', 'X', '--db', '16'], 'Redis has 16 dbs'),
    (['broader', 'X', '--db', 'one'], "not a whole number 0 or more: 'one'"),
    (['ancestors', 'X', '--depth', '-1'], "not a whole number 0 or more: '-1'"),
    (['export', 'X', 'out.json', '--format', 'json'], "invalid choice: 'json'"),
    (['load', 'klingon'], "Unsupported language 'klingon'"),
    ([], 'the following arguments are required: COMMAND'),
])
def test_a_mistake_in_the_command_line_is_status_2(server, capsys, argv, message):
    with pytest.raises(SystemExit) as stopped:
        cli.main(argv)

    assert stopped.value.code == 2
    assert message in capsys.readouterr().err


# --- ancestors, descendants, path, export ---------------------------------------

def test_ancestors_come_nearest_first(server, capsys):
    assert run(capsys, 'ancestors', 'Debugging', '--depth', '2') == (
        0, 'Computer programming\nSoftware development\nSoftware engineering\n', '')


def test_distances_come_first_with_a_tab(server, capsys):
    status, out, _ = run(capsys, 'ancestors', 'Category:Debugging', '--distances')

    assert (status, out) == (0, '1\tComputer programming\n2\tSoftware development\n'
                                '2\tSoftware engineering\n3\tComputing\n')


def test_descendants(server, capsys):
    status, out, _ = run(capsys, 'descendants', 'Software engineering', '-d', '1')

    assert (status, out) == (0, 'Computer programming\nSoftware development\n')


def test_path_prints_the_chain(server, capsys):
    assert run(capsys, 'path', 'Debugging', 'Computing') == (
        0, 'Debugging\nComputer programming\nSoftware engineering\nComputing\n', '')


def test_no_path_is_status_1(server, capsys):
    status, out, err = run(capsys, 'path', 'Computing', 'Debugging')

    assert (status, out) == (1, '')
    assert "no chain of broader categories leads from 'Computing' up to 'Debugging'" in err


def test_a_path_from_an_unknown_category_says_which(server, capsys):
    status, _, err = run(capsys, 'path', 'Debugging', 'Nowhere')

    assert status == 1
    assert "'Nowhere' is not a category" in err


def test_export_writes_a_file(server, capsys, tmp_path):
    path = tmp_path / 'tree.csv'

    status, out, err = run(capsys, 'export', 'Software engineering', str(path), '--depth', '1')

    assert (status, out) == (0, '')
    assert path.read_text() == ('narrower,broader\nComputer programming,Software engineering\n'
                                'Software development,Software engineering\n')
    assert err == 'Wrote 2 relations between 3 categories to {}, as csv\n'.format(path)


def test_export_infers_graphml_and_goes_up(server, capsys, tmp_path):
    path = tmp_path / 'up.graphml'

    status, _, _ = run(capsys, 'export', 'Debugging', str(path), '--direction', 'broader',
                       '--quiet')

    assert status == 0
    assert path.read_text().count('<edge ') == 5


def test_export_to_stdout(server, capsys):
    status, out, _ = run(capsys, 'export', 'Computer programming', '-', '--depth', '1')

    assert (status, out) == (0, 'narrower,broader\nDebugging,Computer programming\n')


def test_export_of_a_language_that_is_not_loaded(server, capsys, tmp_path):
    server.dbs[0].strings.clear()

    status, _, err = run(capsys, 'export', 'Debugging', str(tmp_path / 'out.csv'))

    assert status == 1
    assert "'en' is not loaded in Redis db 0" in err
    assert os.listdir(tmp_path) == []


# --- languages, status ----------------------------------------------------------

def test_languages_lists_codes_aliases_and_prefixes(capsys):
    status, out, _ = run(capsys, 'languages')
    lines = out.splitlines()

    assert status == 0
    assert lines[0].split() == ['code', 'language', 'prefix', 'also', 'accepted']
    assert len(lines) == 1 + len(fastcat.FastCat.get_supported_languages())
    assert lines[3].split() == ['en', 'English', 'Category:', 'eng', 'en-GB', 'en-US', 'en-CA',
                                'en-NZ']
    assert lines[-1].split() == ['ua', 'Ukrainian', 'Категорія:', 'ukr', 'uk', 'ua-UA', 'uk-UA']


def test_status_shows_what_each_db_holds(server, capsys):
    store._write({'en': 0, 'de': 1, 'et': 2, 'cs': 3, 'ja': 7, 'pt': 8})
    server.add(1, GERMAN, language='de', engine='databus')
    server.add(2, loaded=False)
    server.add(3, GERMAN[:1], loaded=False)
    server.add(4, GERMAN, language='pl', engine='wiki-archive')
    server.add(5, GERMAN[:1], loaded=False)
    # Loaded before 0.3.0, without a language or an engine recorded
    server.add(6, GERMAN)
    server.add(7, GERMAN, language='ru', engine='wiki-archive')
    # Loaded by 0.3.0 to 0.3.2, with only the engine recorded
    server.add(8, GERMAN, engine='wiki-archive')

    status, out, _ = run(capsys, 'status')

    assert status == 0
    assert out.splitlines() == [
        'db  language  engine        keys  note',
        '0   en        wiki-archive  11',
        '1   de        databus       8',
        '2   et        -             0     not loaded',
        '3   cs        -             2     not loaded: an interrupted load?',
        "4   pl        wiki-archive  8     not in fastcat's mapping",
        '5   -         -             2     not loaded by fastcat',
        '6   ?         wiki-archive  6     language not recorded',
        '7   ru        wiki-archive  8     the mapping gives this db to ja',
        '8   pt        wiki-archive  7     language from the mapping',
    ]


def test_status_stops_at_the_last_db_the_server_has(server, capsys):
    out_of_range = redis.ResponseError('ERR DB index is out of range')
    for db in range(1, 16):
        server.add(db, loaded=False).fail(error=out_of_range)

    status, out, _ = run(capsys, 'status')

    assert (status, len(out.splitlines())) == (0, 2)


# --- load -----------------------------------------------------------------------

@pytest.fixture
def estonian_dump(tmp_path, monkeypatch):
    path = tmp_path / 'et.nt.bz2'
    with bz2.open(path, 'wt', encoding='utf-8') as dump:
        dump.write('<http://et.dbpedia.org/resource/Kategooria:Tallinn> '
                   '<http://www.w3.org/2004/02/skos/core#broader> '
                   '<http://et.dbpedia.org/resource/Kategooria:Eesti_linnad> .\n')
    monkeypatch.setattr(interface, 'skos_file_for', lambda language, engine: str(path))


def test_load_gives_the_language_a_db_and_fills_it(server, estonian_dump, capsys):
    status, out, err = run(capsys, 'load', 'est')

    assert (status, out) == (0, '')
    assert store.get_slot('et') == 1
    assert server.dbs[1].sets == {'b:Tallinn': {'Eesti linnad'}, 'n:Eesti linnad': {'Tallinn'}}
    assert server.dbs[1].strings == {'loaded-skos': '1', 'loaded-engine': 'wiki-archive',
                                     'loaded-language': 'et'}
    assert "Gave Redis db 1 to 'et'" in err
    assert "Loaded 1 broader relations between 'et' categories" in err
    assert 'Progress' not in err


def test_load_into_a_db_given(server, estonian_dump, capsys):
    status, _, _ = run(capsys, 'load', 'et', '--db', '12', '--no-progress')

    assert status == 0
    assert server.dbs[12].strings['loaded-language'] == 'et'
    assert not os.path.exists(store.settings_file())


def test_load_quietly(server, estonian_dump, capsys):
    assert run(capsys, 'load', 'et', '-q') == (0, '', '')


def test_load_with_a_progress_bar(server, estonian_dump, capsys):
    status, _, err = run(capsys, 'load', 'et', '--progress')

    assert status == 0
    assert '100.0% Complete' in err


def test_load_on_top_of_another_language_is_an_error(server, estonian_dump, capsys):
    server.add(12, GERMAN, language='de', engine='wiki-archive')

    status, _, err = run(capsys, 'load', 'et', '--db', '12')

    assert status == 1
    assert err.startswith("fastcat: This redis db already holds 'de' categories")


def test_a_second_load_is_skipped(server, capsys):
    status, _, err = run(capsys, 'load', 'en')

    assert status == 0
    assert err == "'en' is already loaded in Redis db 0, from the 'wiki-archive' engine\n"


def test_verbose_shows_details(server, estonian_dump, capsys):
    status, _, err = run(capsys, 'load', 'et', '-v')

    assert status == 0
    assert 'Loading' in err


# --- failures -------------------------------------------------------------------

def test_redis_out_of_reach_is_reported(server, capsys):
    server.dbs[0].fail(error=redis.ConnectionError('Error 61 connecting to localhost:6379.'))

    status, out, err = run(capsys, 'broader', 'Debugging')

    assert (status, out) == (1, '')
    assert err.startswith('fastcat: cannot reach Redis at ')
    assert 'Error 61' in err


def test_a_closed_pipe_ends_the_command_quietly(server, capsys, monkeypatch):
    class ClosedPipe:
        def write(self, text):
            raise BrokenPipeError(32, 'Broken pipe')

        def flush(self):
            raise BrokenPipeError(32, 'Broken pipe')

    monkeypatch.setattr(sys, 'stdout', ClosedPipe())

    assert cli.main(['descendants', 'Computing']) == 1


def test_ctrl_c_is_status_130(server, monkeypatch):
    def interrupted(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(fastcat.FastCat, 'broader', interrupted)

    assert cli.main(['broader', 'Debugging']) == 130


def test_the_logger_is_left_as_it_was(server, capsys):
    logger = logging.getLogger('fastcat')
    before = (list(logger.handlers), logger.level)

    run(capsys, 'broader', 'Debugging', '-v')
    run(capsys, 'broader', 'No such category')

    assert (list(logger.handlers), logger.level) == before


# --- installed ------------------------------------------------------------------

def test_python_m_fastcat_runs_the_command():
    done = subprocess.run([sys.executable, '-m', 'fastcat', '--version'],
                          capture_output=True, text=True, check=False)

    assert (done.returncode, done.stdout) == (0, 'fastcat {}\n'.format(fastcat.__version__))


def test_the_fastcat_command_is_declared():
    # What pip and uv install as the `fastcat` command. CI's package job runs
    # it from the built wheel too.
    with open(Path(__file__).parent.parent / 'pyproject.toml', 'rb') as handle:
        scripts = tomllib.load(handle)['project']['scripts']

    module, _, function = scripts['fastcat'].partition(':')

    assert getattr(importlib.import_module(module), function) is cli.main
