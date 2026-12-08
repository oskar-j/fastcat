"""The ``fastcat`` command, also run as ``python -m fastcat`` (#38).

Every command prints plain text, one item per line, so its output pipes into
``grep``, ``sort`` and the like. What fastcat logs goes to stderr. The exit
status is 0 on success, 1 when there is nothing to show (an unknown
category, no chain between two, a language that is not loaded) or something
fails, and 2 for a mistake in the command line.
"""

import argparse
import contextlib
import logging
import os
import sys

import redis

import fastcat
import fastcat.engines as engines
import fastcat.lang as lang
import fastcat.store as store
from fastcat.interface import DEFAULT_REDIS_HOST, DEFAULT_REDIS_PORT, EXPORT_FORMATS, FastCat
from fastcat.utils import resolve_language

log = logging.getLogger(__name__)

EXAMPLES = '''\
examples:
  fastcat load de                          download and load German
  fastcat broader "Berlin" --lang de       the categories directly above
  fastcat ancestors "Computer programming" --depth 2 --distances
  fastcat path "Debugging" "Computing"     the shortest chain up
  fastcat export "Computer programming" tree.graphml --depth 3
  fastcat status                           what each Redis db holds
'''


class CommandError(Exception):
    """Something to tell the user, ending the command with exit status 1."""


def main(argv=None):
    """Run the ``fastcat`` command with ``argv`` (``sys.argv[1:]`` by default).

    Returns:
        int: The exit status.
    """
    args = _parser().parse_args(argv)

    with _logging_to_stderr(args.log_level):
        try:
            args.run(args)
            sys.stdout.flush()
            return 0

        except CommandError as problem:
            _report(problem)

        except BrokenPipeError:
            # `fastcat descendants ... | head` stopped reading. Python would
            # complain again on exit, flushing stdout into the closed pipe.
            _silence_stdout()

        except redis.ConnectionError as problem:
            _report('cannot reach Redis at {}:{} ({}). --host and --port, or the '
                    'FASTCAT_REDIS_HOST and FASTCAT_REDIS_PORT environment variables, '
                    'say where it is.'.format(args.host, args.port, problem))

        except (ValueError, RuntimeError, OSError, redis.RedisError) as problem:
            # What fastcat raises for anything the user can fix: an unknown
            # name, a full disk, a db that holds another language
            log.debug('Details:', exc_info=True)
            _report(problem)

        except KeyboardInterrupt:
            return 130

        return 1


def _parser():
    parser = argparse.ArgumentParser(
        prog='fastcat',
        description="Wikipedia's category graph in your own Redis.",
        epilog=EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--version', action='version',
                        version='%(prog)s {}'.format(fastcat.__version__))
    commands = parser.add_subparsers(title='commands', metavar='COMMAND', required=True)

    output = argparse.ArgumentParser(add_help=False)
    loudness = output.add_mutually_exclusive_group()
    loudness.add_argument('-q', '--quiet', dest='log_level', action='store_const',
                          const=logging.WARNING, default=logging.INFO,
                          help='only show warnings and errors')
    loudness.add_argument('-v', '--verbose', dest='log_level', action='store_const',
                          const=logging.DEBUG, help='show details too')

    server = argparse.ArgumentParser(add_help=False)
    server.add_argument('--host', default=DEFAULT_REDIS_HOST,
                        help='the Redis server (default: %(default)s, or FASTCAT_REDIS_HOST)')
    server.add_argument('--port', type=int, default=DEFAULT_REDIS_PORT,
                        help='its port (default: %(default)s, or FASTCAT_REDIS_PORT)')

    db = argparse.ArgumentParser(add_help=False)
    db.add_argument('--db', type=_db_number,
                    help="the Redis db to use, instead of the one fastcat's mapping "
                         "gives the language")

    lookup = argparse.ArgumentParser(add_help=False, parents=[output, server, db])
    lookup.add_argument('-l', '--lang', type=_language,
                        help="the language, by any of its codes (default: en, or with "
                             "--db, the one loaded there)")

    walk = argparse.ArgumentParser(add_help=False)
    walk.add_argument('-d', '--depth', type=_whole_number,
                      help='how many levels to go (default: as far as the graph does)')

    def command(name, run, help, parents, **kwargs):
        sub = commands.add_parser(name, help=help, description=help[:1].upper() + help[1:] + '.',
                                  parents=parents, **kwargs)
        sub.set_defaults(run=run)
        return sub

    load = command('load', _load, 'download a language and load it into Redis',
                   [output, server, db])
    load.add_argument('language', type=_language,
                      help='the language, such as de, ger or de-DE (see: fastcat languages)')
    load.add_argument('--engine', choices=engines.implemented_engines,
                      default=engines.DEFAULT_ENGINE,
                      help='where to download it from (default: %(default)s)')
    load.add_argument('--progress', action=argparse.BooleanOptionalAction,
                      help='draw a progress bar on stderr (default: on a terminal, '
                           'unless --quiet)')

    for name, run, help in [('broader', _broader, 'the categories directly above a category'),
                            ('narrower', _narrower, 'the categories directly below one')]:
        command(name, run, help, [lookup]).add_argument(
            'category', help='the category, as Wikipedia writes it')

    for name, help in [('ancestors', 'every category above a category, nearest first'),
                       ('descendants', 'every category below one, nearest first')]:
        sub = command(name, _walk, help, [lookup, walk])
        sub.add_argument('category', help='the category to start from')
        sub.add_argument('--distances', action='store_true',
                         help='put how many levels away each is, and a tab, before it')
        sub.set_defaults(method=name)

    path = command('path', _path, 'the shortest chain of broader categories from one up to '
                   'another', [lookup])
    path.add_argument('start', help='the category to start from')
    path.add_argument('end', help='the category to reach')

    export = command('export', _export, 'write the categories below one, or above it, to a '
                     'CSV or GraphML file', [lookup, walk])
    export.add_argument('category', help='the category to start from')
    export.add_argument('file', help='the file to write, or - for stdout')
    export.add_argument('--format', choices=EXPORT_FORMATS,
                        help='default: graphml for a .graphml file, csv otherwise')
    export.add_argument('--direction', choices=('narrower', 'broader'), default='narrower',
                        help='below the category, or above it (default: %(default)s)')

    command('languages', _languages, 'the supported languages, their codes and category '
            'prefixes', [output])
    command('status', _status, "what each Redis db holds, and which language fastcat's "
            "mapping gives it", [output, server])

    return parser


# --- argument types -------------------------------------------------------------

def _language(text):
    try:
        return resolve_language(text)
    except ValueError as problem:
        raise argparse.ArgumentTypeError(str(problem)) from None


def _db_number(text):
    number = _whole_number(text)

    if number >= store.REDIS_DBS:
        raise argparse.ArgumentTypeError(
            'Redis has {} dbs, numbered 0 to {}'.format(store.REDIS_DBS, store.REDIS_DBS - 1))

    return number


def _whole_number(text):
    try:
        number = int(text)
    except ValueError:
        number = -1

    if number < 0:
        raise argparse.ArgumentTypeError('not a whole number 0 or more: {!r}'.format(text))

    return number


# --- commands -------------------------------------------------------------------

def _load(args):
    store.load_settings()

    if args.db is None:
        try:
            args.db = store.get_slot(args.language)
        except ValueError:
            args.db = store.save_settings(args.language)

    progress = args.progress

    if progress is None and args.log_level > logging.INFO:
        progress = False

    with _client(args, args.db) as client:
        FastCat(db=client, language=args.language, engine=args.engine).load(
            progress_bar=progress)


def _broader(args):
    _lookup(args, 'broader')


def _narrower(args):
    _lookup(args, 'narrower')


def _lookup(args, method):
    with _fastcat(args) as f:
        found = getattr(f, method)(args.category)

        if not found:
            _explain(f, args, args.category)

        _print_lines(sorted(found))


def _walk(args):
    with _fastcat(args) as f:
        found = getattr(f, args.method)(args.category, depth=args.depth)

        if not found:
            _explain(f, args, args.category)

        if args.distances:
            _print_lines('{}\t{}'.format(distance, name) for name, distance in found.items())
        else:
            _print_lines(found)


def _path(args):
    with _fastcat(args) as f:
        chain = f.path(args.start, args.end)

        if chain is None:
            for name in (args.start, args.end):
                _explain(f, args, name)

            raise CommandError('no chain of broader categories leads from {!r} up to {!r}. '
                               'For the way down, swap them.'.format(args.start, args.end))

        _print_lines(chain)


def _export(args):
    with _fastcat(args) as f:
        if not f.is_loaded():
            _explain(f, args, args.category)

        file = sys.stdout if args.file == '-' else args.file
        f.export(args.category, file, depth=args.depth, format=args.format,
                 direction=args.direction)


def _languages(args):
    rows = []

    for name, entry in sorted(lang.available_languages.items()):
        also = [entry.alternate]

        if entry.wikipedia_mapping != entry.id:
            also.append(entry.wikipedia_mapping)

        also += [_locale(locale) for locale in entry.locales]
        rows.append([entry.id, name, entry.category_prefix, ' '.join(also)])

    _print_table(['code', 'language', 'prefix', 'also accepted'], rows)


def _status(args):
    store.load_settings()
    rows = []

    for db in range(store.REDIS_DBS):
        with _client(args, db) as client:
            pipe = client.pipeline(transaction=False)
            pipe.dbsize()
            pipe.get('loaded-skos')
            pipe.get('loaded-engine')
            pipe.get('loaded-language')

            try:
                keys, loaded, engine, language = pipe.execute()
            except redis.ResponseError:
                if db == 0:
                    raise
                # A server set up with fewer dbs
                break

        mapped = store.get_language_id(db)

        if not keys and mapped is None:
            continue

        rows.append(_status_row(db, keys, loaded, _decoded(engine), _decoded(language), mapped))

    _print_table(['db', 'language', 'engine', 'keys', 'note'], rows)


def _status_row(db, keys, loaded, engine, language, mapped):
    if not loaded:
        if mapped is None:
            note = 'not loaded by fastcat'
        elif keys:
            note = 'not loaded: an interrupted load?'
        else:
            note = 'not loaded'

        return [db, mapped or '-', '-', keys, note]

    # Loaded before 0.3.0, which only had the wiki archive
    engine = engine or engines.WIKI_ARCHIVE

    if language is None:
        # Loaded before 0.3.3, which did not record the language
        note = 'language not recorded' if mapped is None else 'language from the mapping'
        language = mapped or '?'
    elif mapped is None:
        note = "not in fastcat's mapping"
    elif mapped != language:
        note = 'the mapping gives this db to {}'.format(mapped)
    else:
        note = ''

    return [db, language, engine, keys, note]


# --- helpers --------------------------------------------------------------------

def _client(args, db):
    """A Redis client on db ``db`` of the server the options name."""
    return redis.Redis(host=args.host, port=args.port, db=db)


@contextlib.contextmanager
def _fastcat(args):
    """A FastCat for a lookup, on the language's db, closed afterwards.

    Without ``--db`` that is the db fastcat's mapping gives the language. A
    language without one has nothing loaded, and is not given one, as
    ``FastCat(language=...)`` would.
    """
    store.load_settings()

    if args.db is None:
        args.lang = args.lang or 'en'

        try:
            args.db = store.get_slot(args.lang)
        except ValueError:
            raise CommandError('{!r} is not loaded, as fastcat has not given it a Redis db '
                               'yet. Load it with: fastcat load {}'.format(
                                   args.lang, args.lang)) from None

    with _client(args, args.db) as client:
        if args.lang is None:
            # Only needed for its category prefix
            args.lang = _decoded(client.get('loaded-language')) or (
                store.get_language_id(args.db))

        yield FastCat(db=client, language=args.lang)


def _explain(f, args, name):
    """Raise a CommandError saying why there is nothing for ``name``, unless
    there just is nothing: a category at the top or bottom of the graph."""
    where = 'Redis db {}'.format(args.db)

    if not f.is_loaded():
        if args.lang is None:
            raise CommandError('nothing is loaded in {}. Load a language into it with: '
                               'fastcat load LANGUAGE --db {}'.format(where, args.db))

        raise CommandError('{!r} is not loaded in {}. Load it with: fastcat load {}{}'.format(
            args.lang, where, args.lang, '' if args.db == store.languages.get(args.lang)
            else ' --db {}'.format(args.db)))

    if not f.exists(name):
        raise CommandError('{!r} is not a category in {} ({}).'.format(
            name, where, args.lang or 'language unknown'))


def _decoded(value):
    return value.decode('utf-8') if isinstance(value, bytes) else value


def _locale(locale):
    """``pt-br`` as it is usually written, ``pt-BR``."""
    language, _, region = locale.partition('-')
    return '{}-{}'.format(language, region.upper()) if region else language


def _print_lines(lines):
    for line in lines:
        print(line)


def _print_table(header, rows):
    rows = [header] + [['' if cell is None else str(cell) for cell in row] for row in rows]
    widths = [max(len(row[column]) for row in rows) for column in range(len(header) - 1)]

    for row in rows:
        print('  '.join([cell.ljust(width) for cell, width in zip(row, widths)] + [row[-1]])
              .rstrip())


def _report(problem):
    print('fastcat: {}'.format(problem), file=sys.stderr)


def _silence_stdout():
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
    except (AttributeError, OSError, ValueError):
        # Not a real file, as under a test runner
        pass


class _Formatter(logging.Formatter):
    """fastcat's messages as they are, and anything else with its level."""

    def format(self, record):
        message = super().format(record)

        if record.levelno == logging.INFO:
            return message

        return '{}: {}'.format(record.levelname.lower(), message)


@contextlib.contextmanager
def _logging_to_stderr(level):
    """Show the ``fastcat`` logger's messages on stderr, from ``level`` up."""
    logger = logging.getLogger('fastcat')
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_Formatter('%(message)s'))
    previous = logger.level
    logger.addHandler(handler)
    logger.setLevel(level)

    try:
        yield
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)
