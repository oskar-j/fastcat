#!/usr/bin/env python

import os
import re
import bz2
import contextlib
import csv
import hashlib
import http.client
import logging
import operator
import sys
import time
import warnings
from dataclasses import dataclass
from xml.sax.saxutils import escape
from fastcat.utils import (normalize_category, normalize_language, print_progress_bar,
                           get_wikipedia_mapping, resolve_language, wants_progress_bar)
from urllib import error, request, parse
import redis
import fastcat.paths as paths
import fastcat.store as store
import fastcat.lang as languages
import fastcat.engines as engines
from fastcat.engines import DEFAULT_ENGINE, skos_source, validate_engine

# A child of the 'fastcat' logger, like every fastcat module's. fastcat only
# logs; whether anything is shown is up to the app (#34).
log = logging.getLogger(__name__)


def skos_file_for(language, engine=DEFAULT_ENGINE):
    """Local path fastcat caches a language's dump at."""
    return os.path.join(paths.data_dir(), _skos_name(language, engine))


def _skos_name(language, engine):
    # The engine is part of the name so dumps of the same language from
    # different sources cannot overwrite each other.
    return 'skos-{}-{}.nt.bz2'.format(engine, language)


# Up to 0.3.5 the dumps and the mapping lived inside the package. 0.3.6 moved
# them out (#33); FastCat() now only warns about any left there, once per
# process.
_legacy_files_checked = False


def _warn_about_legacy_files_once():
    global _legacy_files_checked

    if _legacy_files_checked:
        return

    _legacy_files_checked = True
    found = paths.legacy_files()

    if not found:
        return

    if paths.LEGACY_SETTINGS in found and not os.path.exists(store.settings_file()):
        consequence = ('Until then the language -> Redis db mapping in there is ignored, '
                       'so a language may be given a db that already holds another one.')
    else:
        consequence = 'Otherwise delete them; any dump needed is downloaded again.'

    warnings.warn(
        'fastcat 0.3.5 and earlier kept their files in {}, and these are still there: {}. '
        'fastcat 0.4.0 no longer uses or moves them. Move them into {} (all of them go '
        'straight in, without the data/ and settings/ folders), or install fastcat 0.3.6 '
        'and create a FastCat() once, which moves them for you. {}'.format(
            paths.LEGACY_DIR, ', '.join(found), paths.data_dir(), consequence),
        RuntimeWarning, stacklevel=3)


# Where to look for Redis unless the caller says otherwise. The environment
# variables make a containerised Redis (see docker-compose.yml) usable without
# passing connection arguments around.
DEFAULT_REDIS_HOST = os.environ.get('FASTCAT_REDIS_HOST', 'localhost')
DEFAULT_REDIS_PORT = int(os.environ.get('FASTCAT_REDIS_PORT', 6379))

#: Redis commands buffered before a pipeline is flushed. Without batching each
#: triple costs two full round-trips, which dominates the load time.
DEFAULT_BATCH_SIZE = 10000

#: Seconds a download may go without receiving anything before it is given up.
DOWNLOAD_TIMEOUT = 60

DOWNLOAD_CHUNK_SIZE = 1024 * 1024

#: Categories whose links one pipeline fetches while walking the category
#: graph (:meth:`FastCat.ancestors` and the like). A level of the walk is one
#: round-trip to Redis unless it is wider than this.
WALK_BATCH_SIZE = 10000

#: The file formats :meth:`FastCat.export` writes.
EXPORT_FORMATS = ('csv', 'graphml')

#: The ways :meth:`FastCat.export` walks, and the links each follows.
_DIRECTIONS = {'narrower': 'n:', 'broader': 'b:'}


class DamagedDumpError(RuntimeError):
    """A cached dump turned out to be incomplete or corrupt while loading."""


@dataclass(frozen=True)
class LoadResult:
    """What :meth:`FastCat.load` did.

    Attributes:
        language (str): The language's fastcat id, such as ``'de'``.
        engine (str): The engine the db's data comes from. For a skipped
            load, that is the engine it was loaded from earlier.
        db (int): The Redis db the language is in, or None if the client
            does not say.
        skipped (bool): The language was loaded already, so nothing was done.
        downloaded (bool): The dump was downloaded first, rather than found
            in the data directory.
        relations (int): Broader relations loaded, or None if skipped.
    """
    language: str
    engine: str
    db: int | None
    skipped: bool
    downloaded: bool = False
    relations: int | None = None


@dataclass(frozen=True)
class ExportResult:
    """What :meth:`FastCat.export` wrote.

    Attributes:
        file (str): The path written to, or None for a file object.
        format (str): ``'csv'`` or ``'graphml'``.
        categories (int): Categories in the export, the one it starts from
            included.
        relations (int): Broader relations written, as (narrower, broader)
            pairs.
    """
    file: str | None
    format: str
    categories: int
    relations: int


def _text(value):
    """A string from Redis, which answers in bytes unless the client was
    made with ``decode_responses=True``."""
    return value.decode('utf-8') if isinstance(value, bytes) else value


def _check_depth(depth):
    """``depth`` as an int, or None for no limit.

    Raises:
        TypeError: ``depth`` is not a whole number.
        ValueError: ``depth`` is negative.
    """
    if depth is None:
        return None

    depth = operator.index(depth)

    if depth < 0:
        raise ValueError(
            'depth must be 0 or more, or None for no limit; got {}'.format(depth))

    return depth


class _CsvWriter:
    """Writes an export as CSV: a ``narrower,broader`` header, then a row per
    relation."""

    def __init__(self, handle):
        self._rows = csv.writer(handle, lineterminator='\n')
        self._rows.writerow(['narrower', 'broader'])

    def nodes(self, names, distance):
        # An edge list has no room for them
        pass

    def edges(self, pairs):
        self._rows.writerows(pairs)

    def close(self):
        pass


_GRAPHML_HEAD = '''\
<?xml version="1.0" encoding="UTF-8"?>
<graphml xmlns="http://graphml.graphdrawing.org/xmlns"
         xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
         xsi:schemaLocation="http://graphml.graphdrawing.org/xmlns
           http://graphml.graphdrawing.org/xmlns/1.0/graphml.xsd">
  <key id="label" for="node" attr.name="label" attr.type="string"/>
  <key id="distance" for="node" attr.name="distance" attr.type="int"/>
  <graph id="categories" edgedefault="directed">
'''

_GRAPHML_TAIL = '''\
  </graph>
</graphml>
'''


class _GraphMLWriter:
    """Writes an export as GraphML, a directed graph with an edge from each
    narrower category to its broader one.

    Nodes are ``n0``, ``n1``, ... since GraphML ids cannot hold spaces. The
    category name is the node's ``label``, and ``distance`` is how many
    levels it is from the category the export starts from. Each node is
    written before the first edge that needs it, so the file streams out as
    the walk goes.
    """

    def __init__(self, handle):
        self._handle = handle
        self._ids = {}
        handle.write(_GRAPHML_HEAD)

    def nodes(self, names, distance):
        for name in names:
            node = 'n{}'.format(len(self._ids))
            self._ids[name] = node
            self._handle.write(
                '    <node id="{}"><data key="label">{}</data>'
                '<data key="distance">{}</data></node>\n'.format(node, escape(name), distance))

    def edges(self, pairs):
        ids = self._ids
        self._handle.writelines('    <edge source="{}" target="{}"/>\n'.format(
            ids[narrower], ids[broader]) for narrower, broader in pairs)

    def close(self):
        self._handle.write(_GRAPHML_TAIL)


@contextlib.contextmanager
def _verbose_output(verbose):
    """Show the 'fastcat' logger's messages on stdout for ``load(verbose=...)``,
    which printed them up to 0.4.0: ``INFO`` and up, or ``DEBUG`` and up for
    2 or more.
    """
    if not verbose:
        yield
        return

    level = logging.DEBUG if verbose > 1 else logging.INFO
    logger = logging.getLogger('fastcat')
    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter('%(message)s'))
    previous = logger.level

    if logger.getEffectiveLevel() > level:
        logger.setLevel(level)

    logger.addHandler(handler)

    try:
        yield
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)


# Built once: _name() runs twice for every relation in a dump
_CATEGORY_URI_PREFIXES = {language.id: languages.category_uri_prefix(language)
                          for language in languages.available_languages.values()}

ntriple_pattern = re.compile(r'^<(.+)> <(.+)> <(.+)> \.\n$')
ntriple_pattern_wide = re.compile(r'^<(.+)> <(.+)> <(.+)> <(.+)> \.\n$')


class FastCatBase(object):

    def _download(self, language, engine=DEFAULT_ENGINE):
        normalized_language = normalize_language(language)
        wikipedia_mapping = get_wikipedia_mapping(normalized_language)

        source = skos_source(wikipedia_mapping, engine)
        skos_file = skos_file_for(normalized_language, engine)

        log.info('Downloading the %r dump from %s to %s', normalized_language, source.url,
                 skos_file)
        started = time.monotonic()

        # Only now, so nothing is written until there is something to write
        paths.ensure_data_dir()

        # The dump only takes its real name once it is complete and verified.
        # load() uses any file of that name as it is, so a partial download
        # left there would fail every later load (#27).
        partial = paths.partial_name(skos_file)

        try:
            target = open(partial, 'xb')
        except OSError as exc:
            raise paths.unwritable(os.path.dirname(skos_file), exc) from exc

        try:
            with target:
                received, expected = self._fetch(source.url, target)

            if expected is not None and received != expected:
                raise RuntimeError(
                    'The download of the {!r} dump from {} ended early: got '
                    '{} of {} bytes. Nothing was cached; run load() again to '
                    'retry.'.format(normalized_language, source.url, received, expected))

            # The Databus publishes a checksum per file; the wiki archive does not.
            if source.sha256:
                digest = self._sha256(partial)

                if digest != source.sha256:
                    raise RuntimeError(
                        'Checksum mismatch for the {!r} dump downloaded from {}: '
                        'expected {}, got {}. The file has been discarded.'.format(
                            normalized_language, source.url, source.sha256, digest))

                log.debug('Checksum verified (sha256 %s)', digest)

            os.replace(partial, skos_file)

        except error.HTTPError as http_error:
            # It holds the response, and with it the connection (#44). The
            # error message only needs the status.
            http_error.close()
            raise RuntimeError(
                'Could not download the SKOS dump for language {!r} from {} '
                '({}). The {!r} engine may no longer serve this file.'.format(
                    normalized_language, source.url, http_error, engine)) from http_error

        except (OSError, http.client.HTTPException) as interrupted:
            # A refused or dropped connection, a timeout, a full disk
            raise RuntimeError(
                'The download of the {!r} dump from {} was interrupted ({!r}). '
                'Nothing was cached; run load() again to retry.'.format(
                    normalized_language, source.url, interrupted)) from interrupted

        finally:
            # Whatever went wrong, KeyboardInterrupt included
            self._discard(partial)

        log.info('Downloaded %.1f MB in %.1fs', received / 1e6, time.monotonic() - started)

    @staticmethod
    def _fetch(url, target):
        """Stream ``url`` into the open file ``target``.

        Returns:
            tuple: Bytes received, and bytes announced (None if unannounced).
        """
        with request.urlopen(url, timeout=DOWNLOAD_TIMEOUT) as response:
            announced = response.headers.get('Content-Length')
            expected = int(announced) if announced and announced.isdigit() else None
            received = 0

            for chunk in iter(lambda: response.read(DOWNLOAD_CHUNK_SIZE), b''):
                target.write(chunk)
                received += len(chunk)

        return received, expected

    @staticmethod
    def _discard(path):
        paths.discard(path)

    @staticmethod
    def _sha256(path, chunk_size=1024 * 1024):
        digest = hashlib.sha256()

        with open(path, 'rb') as handle:
            for chunk in iter(lambda: handle.read(chunk_size), b''):
                digest.update(chunk)

        return digest.hexdigest()

    def _name(self, url, language):
        """The category name in a DBpedia resource URI, such as ``Fromage`` in
        ``http://fr.dbpedia.org/resource/Catégorie:Fromage``.

        Returns:
            str: The name, or None if ``url`` is not one of ``language``'s
            categories.

        Raises:
            NotImplementedError: fastcat does not support ``language``.
        """
        try:
            prefix = _CATEGORY_URI_PREFIXES[language]
        except KeyError:
            raise NotImplementedError(
                'No category prefix for language {!r}'.format(language)) from None

        if len(url) <= len(prefix) or not url.startswith(prefix):
            return None

        return parse.unquote(url[len(prefix):].replace("_", " "))


class FastCat(FastCatBase):

    def __init__(self, db=None, language=None, engine=DEFAULT_ENGINE, **kwargs):
        """Creates a new FastCast object, an interface to Wikipedia categories.

        The __init__ method creates the FastCat object, which acts as the main and only
        interface in communicating with the Redis server (where the Wikipedia categories are
        first loaded (stored) and then retrieved on demand). Default settings mean that you're connecting
        to a Redis instance on the localhost and 6379 port, and your current language of categories is English.
        It's possible to pass your own Redis client object into the 'db' arg, or,
        alternatively, custom args to the Redis client __init__ method.

        Note:
            No need to pass any extra arguments if you don't understand what you're doing

        Args:
            db (:obj:`Redis`, optional): Custom Redis client. It is used as it
                is: whatever db it points at holds this object's language.
            language (:obj:`str`, optional): Choose the default language, by its
                code (``'de'``), ISO 639-2 code (``'ger'``), locale (``'de-DE'``)
                or DBpedia code (``'uk'`` for Ukrainian).
            engine (:obj:`str`, optional): Where dumps are downloaded from. Defaults to
                ``'wiki-archive'``. See :mod:`fastcat.engines`.
            kwargs (:obj:`dict`, optional): Any arguments, which you wish to pass to the Redis client.

        Raises:
            ValueError: The engine name or the language is not recognised.
            RuntimeError: The language has no db yet, and the mapping that
                gives it one cannot be saved, because fastcat's data
                directory (:meth:`get_data_dir`) is not writable.

        """

        super(FastCatBase, self).__init__()

        # Fail before touching redis (or the slot store) if the caller asked
        # for an engine that cannot download anything, or a language fastcat
        # does not support
        validate_engine(engine)
        self.engine = engine

        if language is not None:
            language = resolve_language(language)

        # Load most recent language-redis mapping
        store.load_settings()
        _warn_about_legacy_files_once()

        # Anything not set here is left at the redis client's own default
        options = {'host': DEFAULT_REDIS_HOST, 'port': DEFAULT_REDIS_PORT}
        options.update(kwargs)

        # Initialize redis client object
        if db is None:

            if language is None:

                # Check if language-redis mapping is ok
                assert 'en' in store.languages

                # Initialize connection for English dataset
                db = redis.Redis(**options)  # default is db=0
                language = 'en'
            else:

                # Initialize connection for any other language dataset
                try:
                    slot = store.get_slot(language)
                except ValueError:
                    slot = store.save_settings(language)

                db = redis.Redis(db=slot, **options)

        # There must be always only one redis client
        self.db = db

        # The language load() fills this db with and get_current_language()
        # reports. Given explicitly, it holds even for a client of the caller's
        # own, whatever db that points at (#23). Left out with such a client,
        # it is None and looked up from the client's db slot instead.
        self.language = language

    def switch_language(self, language):
        """Switch language on an existing FastCat object.

        The object moves to the language's own db on the same Redis server,
        keeping its connection settings (host, port, password, SSL, ...),
        those of a client passed in as ``db`` included. A language with no
        db yet is given one and loaded.

        Raises:
            ValueError: The language is not recognised.
        """
        language = resolve_language(language)

        try:
            slot = store.get_slot(language)
            new = False
        except ValueError:
            slot = store.save_settings(language)
            new = True

        self.db = self._client_on(slot)
        self.language = language

        if new:
            self.load(language)

    def _client_on(self, slot):
        """A client on db ``slot`` of the server this object is connected to.

        Built from the current client's connection pool, so whatever that was
        set up with (host, port, password, SSL, a unix socket, timeouts)
        carries over. It used to be rebuilt from the constructor's keyword
        arguments, which a client passed in as ``db`` leaves empty, so it
        reconnected to localhost:6379 (#28).
        """
        pool = self.db.connection_pool

        return redis.Redis(connection_pool=redis.ConnectionPool(
            connection_class=pool.connection_class,
            max_connections=pool.max_connections,
            **dict(pool.connection_kwargs, db=slot)))

    def get_current_language(self):
        """Get current language, as a pycountry record, or None if unknown.

        That is the language given to the constructor (or to
        :meth:`switch_language`), and otherwise whichever language the slot
        store assigns to the client's db.
        """
        language = self._language_id()

        return None if language is None else store.language_info(language)

    def _db_index(self):
        """The client's db number, or None for a client without a
        connection pool to tell."""
        pool = getattr(self.db, 'connection_pool', None)

        return None if pool is None else pool.connection_kwargs.get('db', 0)

    def _language_id(self):
        """The fastcat id of this object's language, or None if unknown."""
        if self.language is not None:
            return self.language

        return store.get_language_id(self._db_index())

    @staticmethod
    def get_supported_languages():
        """Get list of supported languages."""
        return languages.available_languages.keys()

    @staticmethod
    def get_data_dir():
        """Get the directory fastcat keeps its downloaded dumps and its
        language -> Redis db mapping in.

        That is the ``FASTCAT_DATA_DIR`` environment variable if it is set,
        and otherwise the user's cache directory: ``~/.cache/fastcat`` on
        Linux, ``~/Library/Caches/fastcat`` on macOS and
        ``%LOCALAPPDATA%\\fastcat\\Cache`` on Windows. It is created on first
        use.
        """
        return paths.data_dir()

    @staticmethod
    def get_supported_engines():
        """Get every known download engine, implemented or not.

        See :func:`get_implemented_engines` for the ones that work today.
        """
        return engines.available_engines

    @staticmethod
    def get_implemented_engines():
        """Get the download engines that can actually fetch a dump."""
        return engines.implemented_engines

    def broader(self, cat):
        """The categories directly above ``cat``, in no particular order.

        ``cat`` may be written as Wikipedia writes it: ``Computer
        programming``, ``Category:Computer_programming``,
        ``computer programming`` (see :meth:`exists`).

        Returns:
            list: Category names, or ``[]`` if ``cat`` has none or is not a
            known category; :meth:`exists` tells those apart.
        """
        return self._members('b:', cat)

    def narrower(self, cat):
        """The categories directly below ``cat``, in no particular order.

        ``cat`` may be written as Wikipedia writes it, as for :meth:`broader`.

        Returns:
            list: Category names, or ``[]`` if ``cat`` has none or is not a
            known category; :meth:`exists` tells those apart.
        """
        return self._members('n:', cat)

    def exists(self, cat):
        """Whether ``cat`` is a category in this object's db.

        That is any category above or below another one in the dump. Names
        are looked up as given first. If that is not a known category, they
        are looked up as fastcat stores them (:func:`fastcat.utils.normalize_category`):
        percent-decoded, with spaces for underscores, without the
        ``Category:`` prefix or the language's own, and with a capital first
        letter. The few stored names that look otherwise, such as German's
        ``Kategorie:Wartung``, still match as given.

        ``cat in f`` does the same. Both are False for every name while
        nothing is loaded (see :meth:`is_loaded`).
        """
        key = self._normalize(cat)
        keys = ['b:' + cat, 'n:' + cat]

        if key != cat:
            keys += ['b:' + key, 'n:' + key]

        return self.db.exists(*keys) > 0

    def __contains__(self, cat):
        return self.exists(cat)

    def is_loaded(self):
        """Whether this object's db holds a loaded language."""
        return bool(self.db.get('loaded-skos'))

    def _normalize(self, cat):
        return normalize_category(cat, self._language_id())

    def _members(self, kind, cat):
        """The members of ``cat``'s ``b:`` or ``n:`` set, in one round-trip.

        A name given as fastcat stores it is a single SMEMBERS, as before.
        Otherwise the name as given and its normalised form are both looked
        up, and the one given wins if it is a known category.
        """
        key = self._normalize(cat)

        if key == cat:
            found = self.db.smembers(kind + cat)
        else:
            pipe = self.db.pipeline(transaction=False)
            pipe.smembers(kind + cat)
            pipe.exists('b:' + cat, 'n:' + cat)
            pipe.smembers(kind + key)
            as_given, known, normalized = pipe.execute()
            found = as_given if known else normalized

        return [_text(member) for member in found]

    def ancestors(self, cat, depth=None):
        """Every category above ``cat``, with how many levels up it is.

        The walk goes breadth-first along broader links, so each category
        is reached by its shortest route, and cycles in Wikipedia's category
        graph end it rather than trap it. It takes one round-trip to Redis
        per level (see :data:`WALK_BATCH_SIZE`).

        Args:
            cat (str): A category, written as for :meth:`broader`.
            depth (:obj:`int`, optional): How many levels to go up. None,
                the default, goes as far as the graph does. In English that
                is about 10,000 categories over some 50 levels.

        Returns:
            dict: ``{category: distance}``, 1 for the categories directly
            above ``cat``, nearest first and alphabetical within a distance.
            ``cat`` itself is left out, even where a cycle leads back to it.
            Empty if ``cat`` has nothing above it or is not a known category.

        Raises:
            ValueError: ``depth`` is negative.
        """
        return self._distances(cat, 'b:', depth)

    def descendants(self, cat, depth=None):
        """Every category below ``cat``, with how many levels down it is.

        As :meth:`ancestors`, along narrower links. Mind the depth: the
        graph's cycles connect nearly everything, so without a limit the
        walk down from most English categories reaches over a million.

        Returns:
            dict: ``{category: distance}``, nearest first and alphabetical
            within a distance, without ``cat`` itself.
        """
        return self._distances(cat, 'n:', depth)

    def path(self, start, end):
        """The shortest chain of broader links from ``start`` up to ``end``.

        The search goes up from ``start`` and down from ``end`` at the same
        time, a level at a time, and stops where the two meet, so it only
        reaches a fraction of the graph. For the way down, swap the two.

        Args:
            start (str): The category to start from, written as for
                :meth:`broader`.
            end (str): The category to reach.

        Returns:
            list: ``[start, ..., end]``, in which each category is a broader
            category of the one before it, and ``[start]`` if the two are
            the same category. None if no chain of broader categories leads
            from ``start`` to ``end``, or either is not a known category.
            Of several shortest chains, the same one every time.
        """
        start, end = self._stored_name(start), self._stored_name(end)

        if start == end:
            return [start] if self._known(start) else None

        # Each side maps a category to the one it was reached from
        up, down = {start: None}, {end: None}
        up_frontier, down_frontier = [start], [end]

        while up_frontier and down_frontier:
            # The narrower side, as it costs less to take a level further
            if len(up_frontier) <= len(down_frontier):
                up_frontier, meeting = self._step(up_frontier, 'b:', up, down)
            else:
                down_frontier, meeting = self._step(down_frontier, 'n:', down, up)

            if meeting is not None:
                return self._chain(meeting, up, down)

        return None

    def export(self, cat, file, depth=None, format=None, direction='narrower'):
        """Write the categories below ``cat``, or above it, to a CSV or
        GraphML file.

        It walks as :meth:`descendants` does (or :meth:`ancestors`, for
        ``direction='broader'``) and writes each link it follows as a
        (narrower, broader) pair: every link from a category it reaches to
        one below it (or above it), except from those ``depth`` levels away,
        where it stops. The file is written as the walk goes, and a path
        only takes its name once the export is complete.

        Args:
            cat (str): The category to start from, written as for
                :meth:`broader`.
            file: A path, or a text file open for writing.
            depth (:obj:`int`, optional): How many levels to go. None, the
                default, goes as far as the graph does (see
                :meth:`descendants`).
            format (:obj:`str`, optional): ``'csv'``, an edge list with a
                ``narrower,broader`` header, or ``'graphml'``, a directed
                graph whose nodes carry the category name as ``label`` and
                its ``distance`` from ``cat``. By default, ``'graphml'`` for
                a path ending in ``.graphml`` and ``'csv'`` otherwise.
            direction (:obj:`str`, optional): ``'narrower'`` for the
                categories below ``cat`` (the default), ``'broader'`` for
                those above it.

        Returns:
            ExportResult: The file, its format, and how many categories and
            relations were written.

        Raises:
            ValueError: ``cat`` is not a known category, or ``depth``,
                ``format`` or ``direction`` is not one fastcat knows. Nothing
                is written then.
        """
        depth = _check_depth(depth)

        if direction not in _DIRECTIONS:
            raise ValueError('direction must be one of {}, got {!r}'.format(
                ', '.join(map(repr, _DIRECTIONS)), direction))

        path = None if hasattr(file, 'write') else os.fsdecode(file)

        if format is None:
            format = 'graphml' if path is not None and path.lower().endswith('.graphml') else 'csv'

        if format not in EXPORT_FORMATS:
            raise ValueError('format must be one of {}, got {!r}'.format(
                ', '.join(map(repr, EXPORT_FORMATS)), format))

        start = self._stored_name(cat)

        if not self._known(start):
            raise ValueError(
                '{!r} is not a category in Redis db {}, so there is nothing to export{}.'.format(
                    cat, self._db_index(),
                    '' if self.is_loaded() else ', and no language is loaded there'))

        if path is None:
            return self._export(start, file, None, depth, format, direction)

        partial = paths.partial_name(path)

        try:
            with open(partial, 'x', encoding='utf-8', newline='') as handle:
                result = self._export(start, handle, path, depth, format, direction)

            os.replace(partial, path)

        finally:
            paths.discard(partial)

        return result

    def _export(self, start, handle, path, depth, format, direction):
        kind = _DIRECTIONS[direction]
        writer = (_GraphMLWriter if format == 'graphml' else _CsvWriter)(handle)
        writer.nodes([start], 0)
        categories, relations = 1, 0

        for distance, links, found in self._walk(start, kind, depth):
            writer.nodes(found, distance)
            pairs = [(member, category) if kind == 'n:' else (category, member)
                     for category, members in links for member in members]
            writer.edges(pairs)
            categories += len(found)
            relations += len(pairs)

        writer.close()
        log.info('Wrote %d relations between %d categories to %s, as %s', relations, categories,
                 path or getattr(handle, 'name', 'a file object'), format)
        return ExportResult(file=path, format=format, categories=categories, relations=relations)

    def _distances(self, cat, kind, depth):
        distances = {}

        for distance, _, found in self._walk(self._stored_name(cat), kind, _check_depth(depth)):
            distances.update(dict.fromkeys(found, distance))

        return distances

    def _walk(self, start, kind, depth):
        """Walk from ``start`` along ``kind`` links (``'b:'`` up, ``'n:'``
        down), breadth-first, up to ``depth`` levels.

        ``start`` must be a name as stored: every name Redis returns is
        one, so only the first needs normalising.

        Yields:
            tuple: For each level, its ``distance`` from ``start``, the
            ``links`` followed to get there (each category of the level
            before, with all of its members), and the categories ``found``
            at this distance, which no shorter route reaches. Sorted, so a
            walk comes out the same every time.
        """
        seen = {start}
        frontier = [start]
        distance = 0

        while frontier and (depth is None or distance < depth):
            distance += 1
            links = list(zip(frontier, self._members_of(frontier, kind)))
            found = sorted({member for _, members in links for member in members} - seen)
            seen.update(found)
            yield distance, links, found
            frontier = found

    def _step(self, frontier, kind, came_from, other):
        """Take one side of :meth:`path`'s search a level further.

        Returns:
            tuple: The categories reached for the first time, and the first
            of them the other side has reached too, or None. Any such
            category is on a shortest chain: up to this level no category
            was reached from both sides, so every chain is at least as long
            as the one through it.
        """
        found = []

        for category, members in zip(frontier, self._members_of(frontier, kind)):
            for member in members:
                if member not in came_from:
                    came_from[member] = category
                    found.append(member)

                    if member in other:
                        return found, member

        return found, None

    @staticmethod
    def _chain(meeting, up, down):
        """:meth:`path`'s answer, from where its two sides met."""
        chain = []
        category = meeting

        while category is not None:
            chain.append(category)
            category = up[category]

        chain.reverse()
        category = down[meeting]

        while category is not None:
            chain.append(category)
            category = down[category]

        return chain

    def _members_of(self, categories, kind):
        """The ``kind`` members of each of ``categories``, sorted, in one
        pipelined round-trip per :data:`WALK_BATCH_SIZE` of them."""
        members = []

        for first in range(0, len(categories), WALK_BATCH_SIZE):
            pipe = self.db.pipeline(transaction=False)

            for category in categories[first:first + WALK_BATCH_SIZE]:
                pipe.smembers(kind + category)

            members += [sorted(map(_text, found)) for found in pipe.execute()]

        return members

    def _stored_name(self, cat):
        """The name ``cat`` is stored under: as given if that is a known
        category, normalised otherwise, as for :meth:`broader`."""
        key = self._normalize(cat)

        if key == cat or self._known(cat):
            return cat

        return key

    def _known(self, cat):
        """Whether ``cat``, as stored, is a category in this db."""
        return self.db.exists('b:' + cat, 'n:' + cat) > 0

    def _loaded_engine(self):
        """Which engine's data populates this redis db, or None if it is empty.

        Data written before 0.3.0 carries no engine marker; the wiki archive
        was the only source then, so that is what it is taken to be.
        """
        if not self.db.get("loaded-skos"):
            return None

        recorded = self.db.get("loaded-engine")

        if recorded is None:
            return engines.WIKI_ARCHIVE

        return recorded.decode('utf-8') if isinstance(recorded, bytes) else recorded

    def _loaded_language(self):
        """Which language populates this redis db, or None if that is unknown.

        Unknown means the db is empty, or was loaded before the language was
        recorded (0.3.3).
        """
        if not self.db.get("loaded-skos"):
            return None

        recorded = self.db.get("loaded-language")

        if recorded is None:
            return None

        return recorded.decode('utf-8') if isinstance(recorded, bytes) else recorded

    def load(self, language=None, verbose=None, progress_bar=None, engine=None,
             batch_size=DEFAULT_BATCH_SIZE):
        """Fill Redis with Wikipedia SKOS data.

        fastcat logs what it does to the ``fastcat`` logger rather than
        printing it, so nothing shows unless your app sets up logging, e.g.
        ``logging.basicConfig(level=logging.INFO)``.

        Args:
            language (:obj:`str`, optional): Language to load. Defaults to the
                language this object is connected to.
            verbose (:obj:`bool` or :obj:`int`, optional): Deprecated, in
                favour of the ``fastcat`` logger. For now, any true value
                still prints its messages to stdout: ``INFO`` ones, and
                ``DEBUG`` ones too for 2 or more.
            progress_bar (:obj:`bool`, optional): Draw a progress bar on
                stderr while loading. By default, only when stderr is a
                terminal or a Jupyter notebook.
            engine (:obj:`str`, optional): Override the object's download engine
                for this call. See :mod:`fastcat.engines`.
            batch_size (:obj:`int`, optional): How many Redis commands to buffer
                before flushing the pipeline. Lower it to cap memory, raise it
                for a little more speed.

        Returns:
            LoadResult: What was done. ``skipped`` is True if the language
            was loaded already.

        Raises:
            ValueError: ``batch_size`` is smaller than 1, or the language is
                not recognised or cannot be worked out.
            RuntimeError: The db already holds another language, or the same
                language from another engine. Also raised when the download
                fails or is interrupted, and when the cached dump turns out
                to be damaged (:class:`DamagedDumpError`). Nothing broken is
                left in the cache, so calling ``load()`` again downloads the
                dump afresh. Also raised when no relation in the dump is
                between the language's categories; the db is then not
                marked loaded.
        """
        if verbose is not None:
            warnings.warn(
                "load()'s verbose argument is deprecated and will be removed in a future "
                "release. fastcat logs to the 'fastcat' logger instead; "
                "logging.basicConfig(level=logging.INFO) shows its messages.",
                DeprecationWarning, stacklevel=2)

        with _verbose_output(verbose):
            return self._load(language, progress_bar, engine, batch_size)

    def _load(self, language, progress_bar, engine, batch_size):
        if batch_size < 1:
            raise ValueError(
                'batch_size must be at least 1, got {!r}'.format(batch_size))

        if language is None:
            language = self._language_id()

            if language is None:
                raise ValueError(
                    'No language to load: this client is on redis db {}, which '
                    'no language is assigned to. Name one, e.g. '
                    'FastCat(db=client, language=\'et\') or '
                    'load(language=\'et\').'.format(self._db_index()))
        else:
            # Everything below (the cache file name, the category-prefix
            # pattern) keys on the normalised id, so 'uk' or 'pt-BR' would
            # otherwise get as far as the download and then fail
            language = resolve_language(language)

        if engine is None:
            engine = self.engine
        validate_engine(engine)

        db = self._db_index()
        loaded_engine = self._loaded_engine()

        if loaded_engine is not None:
            loaded_language = self._loaded_language()

            if loaded_language is not None and loaded_language != language:
                # Otherwise the load would be skipped below as "already
                # loaded", and this language's lookups answered from another
                raise RuntimeError(
                    'This redis db already holds {!r} categories, so it cannot '
                    'also hold {!r}. Flush it first (e.g. FastCat.db.flushdb()) '
                    'or use another db for {!r}.'.format(
                        loaded_language, language, language))

            if loaded_engine != engine:
                # The engines publish different snapshots of Wikipedia. Writing
                # one on top of the other would merge them into a single set of
                # relations belonging to neither.
                raise RuntimeError(
                    'Language {!r} is already loaded in this redis db from the '
                    '{!r} engine, so loading {!r} data would merge two '
                    'different snapshots. Flush this db first (e.g. '
                    'FastCat.db.flushdb()) or point this language at another '
                    'db.'.format(language, loaded_engine, engine))

            log.info('%r is already loaded in Redis db %s, from the %r engine', language, db,
                     loaded_engine)
            return LoadResult(language=language, engine=loaded_engine, db=db, skipped=True)

        skos_file = skos_file_for(language, engine)
        downloaded = not os.path.isfile(skos_file)

        if downloaded:
            self._download(language, engine)

        log.info('Loading %s into Redis db %s', skos_file, db)
        started = time.monotonic()

        try:
            relations = self._insert(skos_file, language, progress_bar, batch_size)
        except DamagedDumpError:
            # Only now that the file is closed (Windows cannot delete an open
            # file), so the next load() downloads the dump afresh
            self._discard(skos_file)
            raise

        # Only once every triple is in, so an interrupted load is not mistaken
        # for a complete one
        self.db.set("loaded-skos", "1")
        self.db.set("loaded-engine", engine)
        self.db.set("loaded-language", language)

        log.info('Loaded %d broader relations between %r categories in %.1fs', relations,
                 language, time.monotonic() - started)
        return LoadResult(language=language, engine=engine, db=db, skipped=False,
                          downloaded=downloaded, relations=relations)

    def _insert(self, skos_file, language, progress_bar, batch_size):
        """Stream a dump's broader relations into Redis as b:/n: pairs.

        Returns:
            int: The relations loaded.

        Raises:
            DamagedDumpError: The dump turned out to be truncated or corrupt.
            RuntimeError: None of the dump's relations is between categories
                of ``language``, which points at a wrong category prefix.
        """
        # Buffer the writes: one SADD per triple means a round-trip to Redis
        # per triple, and there are millions of them.
        pipe = self.db.pipeline(transaction=False)
        pending = 0

        # Broader relations found, and loaded
        relations = inserted = 0

        # Progress is tracked in *compressed* bytes consumed. Counting lines up
        # front would mean decompressing the whole dump into memory first,
        # which is what the previous implementation did.
        # The fallback keeps an empty file from dividing by zero
        total_bytes = os.path.getsize(skos_file) or 1
        draw = wants_progress_bar(progress_bar)
        last_tick = -1

        with open(skos_file, 'rb') as raw, bz2.BZ2File(raw) as uncompressed:

            for line in self._lines(uncompressed, skos_file):

                if draw:
                    # Redrawing on every line puts terminal I/O on the hot
                    # path, so only redraw when the bar would actually change.
                    consumed = min(raw.tell(), total_bytes)
                    tick = consumed * 1000 // total_bytes
                    if tick != last_tick:
                        print_progress_bar(consumed, total_bytes, prefix='Progress:',
                                           suffix='Complete', length=50)
                        last_tick = tick

                text = line.decode('utf-8')

                if text.startswith('#'):
                    # Dumps open with a "# started ..." header line
                    continue

                # Archived dumps are plain n-triples for every language, but the
                # quad (.tql) flavour of the same data is still out there, so both
                # shapes are accepted. Labels (literals) match neither.
                m = ntriple_pattern.match(text) or ntriple_pattern_wide.match(text)

                if not m:
                    continue

                groups = m.groups()

                if len(groups) == 4:
                    s, p, o, meta = groups
                elif len(groups) == 3:
                    s, p, o = groups
                else:
                    raise ValueError

                if p != "http://www.w3.org/2004/02/skos/core#broader":
                    continue

                relations += 1
                narrower = self._name(s, language)
                broader = self._name(o, language)

                if narrower is None or broader is None:
                    # Not one of this language's categories. No dump fastcat
                    # knows has any, but a few must not stop a load.
                    log.debug('Skipped a relation with a category that is not %r: %s', language,
                              s if narrower is None else o)
                    continue

                inserted += 1
                pipe.sadd("b:%s" % narrower, broader)
                pipe.sadd("n:%s" % broader, narrower)
                pending += 2

                if pending >= batch_size:
                    pipe.execute()
                    pending = 0

        if pending:
            pipe.execute()

        if inserted < relations:
            log.info('Skipped %d of %d broader relations, with categories that are not %r',
                     relations - inserted, relations, language)

        if relations and not inserted:
            # Every category had another prefix, so this is most likely the
            # wrong prefix for the language, not a dump without categories
            raise RuntimeError(
                'None of the {} broader relations in {} is between {!r} categories '
                '(URIs starting {}), so nothing was loaded.'.format(
                    relations, skos_file, language, _CATEGORY_URI_PREFIXES[language]))

        if draw and last_tick != 1000:
            # The loop ends the bar itself once the whole file is read
            print_progress_bar(total_bytes, total_bytes, prefix='Progress:',
                               suffix='Complete', length=50)

        return inserted

    @staticmethod
    def _lines(uncompressed, skos_file):
        """The lines of an open dump, reporting a damaged one as such.

        A dump cut short (as 0.3.3 and earlier could leave behind, #27) only
        shows up once decompression reaches the end of it.
        """
        try:
            yield from uncompressed
        except (EOFError, OSError) as damaged:
            raise DamagedDumpError(
                'The cached dump {} is incomplete or damaged ({}), so it has '
                'been deleted. Run load() again to download it afresh.'.format(
                    skos_file, damaged)) from damaged
