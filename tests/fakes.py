"""A stand-in for a Redis server, for offline tests of walks and the command line.

It holds a few categories as fastcat stores them (``b:`` and ``n:`` sets,
the ``loaded-*`` markers) and counts the round-trips made to it.
"""

from types import SimpleNamespace

import redis


class FakeRedis:
    """One db of a fake Redis server."""

    def __init__(self, relations=(), db=0, loaded=True, language=None, engine=None,
                 decode=False):
        self.connection_pool = SimpleNamespace(connection_kwargs={'db': db})
        self.sets = {}
        self.strings = {}
        self.decode = decode
        self.round_trips = 0
        self.closed = False
        self.failure = None
        self.fail_after = 0

        for narrower, broader in relations:
            self.relate(narrower, broader)

        if loaded:
            self.strings['loaded-skos'] = '1'

        if language is not None:
            self.strings['loaded-language'] = language

        if engine is not None:
            self.strings['loaded-engine'] = engine

    def relate(self, narrower, broader):
        self.sets.setdefault('b:' + narrower, set()).add(broader)
        self.sets.setdefault('n:' + broader, set()).add(narrower)

    def _out(self, value):
        if value is None or self.decode:
            return value
        return value.encode('utf-8')

    def fail(self, after=0, error=None):
        """Answer ``after`` more round-trips, then raise ``error`` (a dropped
        connection by default) for every one after that."""
        self.fail_after = self.round_trips + after
        self.failure = error or redis.ConnectionError('Connection reset by peer')

    def _trip(self):
        if self.failure is not None and self.round_trips >= self.fail_after:
            raise self.failure
        self.round_trips += 1

    # Commands, as answered without a pipeline

    def _smembers(self, key):
        return {self._out(member) for member in self.sets.get(key, set())}

    def _exists(self, *keys):
        return sum(key in self.sets or key in self.strings for key in keys)

    def _get(self, key):
        return self._out(self.strings.get(key))

    def _dbsize(self):
        return len(self.sets) + len(self.strings)

    def _sadd(self, key, member):
        self.sets.setdefault(key, set()).add(member)
        return 1

    def _set(self, key, value):
        self.strings[key] = value
        return True

    def __getattr__(self, name):
        command = getattr(type(self), '_' + name, None)

        if command is None:
            raise AttributeError(name)

        def call(*args):
            self._trip()
            return command(self, *args)

        return call

    def pipeline(self, transaction=True):
        return FakePipeline(self)

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()


class FakePipeline:

    def __init__(self, owner):
        self.owner = owner
        self.calls = []

    def __getattr__(self, name):
        command = getattr(type(self.owner), '_' + name, None)

        if command is None:
            raise AttributeError(name)

        def queue(*args):
            self.calls.append((command, args))
            return self

        return queue

    def execute(self):
        self.owner._trip()
        calls, self.calls = self.calls, []
        return [command(self.owner, *args) for command, args in calls]


class FakeServer:
    """Several dbs of one fake Redis server, for ``fastcat.cli._client``."""

    def __init__(self):
        self.dbs = {}

    def add(self, number, relations=(), **kwargs):
        """Put a db on the server, loaded unless ``loaded=False``."""
        self.dbs[number] = FakeRedis(relations, db=number, **kwargs)
        return self.dbs[number]

    def client(self, args, number):
        """A client on db ``number``, which is empty unless added."""
        if number not in self.dbs:
            self.add(number, loaded=False)
        return self.dbs[number]
