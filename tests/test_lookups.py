"""Offline checks on looking categories up by name (#36).

fastcat stores a category as its page title shows it: no prefix, spaces
between words, a capital first letter. Lookups used to match only that, so
``Category:Computer_programming``, the way URLs, wikitext and the MediaWiki
API write it, quietly gave ``[]``. Now any of those spellings works, and
``exists()`` tells a category with nothing above it from no category at all.

A few names in the dumps really are stored in another form (German's
``Kategorie:Wartung``, Estonian's ``Gröönimaa  geograafia`` with two spaces),
so a name is looked up as given first, and only normalised if that is not a
known category.
"""

from types import SimpleNamespace
from urllib import parse

import pytest

from fastcat.interface import FastCat
from fastcat.utils import normalize_category


# --- normalize_category -------------------------------------------------------

@pytest.mark.parametrize('name, language, expected', [
    ('Computer programming', 'en', 'Computer programming'),
    ('Computer_programming', 'en', 'Computer programming'),
    ('computer programming', 'en', 'Computer programming'),
    ('Category:Computer_programming', 'en', 'Computer programming'),
    ('Category%3AComputer_programming', 'en', 'Computer programming'),
    ('category:computer_programming', 'en', 'Computer programming'),
    ('CATEGORY:Computer programming', 'en', 'Computer programming'),
    ('Category: Computer programming', 'en', 'Computer programming'),
    ('  Computer   programming\t', 'en', 'Computer programming'),
    ('Category:Computer programming', None, 'Computer programming'),
    ('C++', 'en', 'C++'),
    ('Kategorie:Berlin', 'de', 'Berlin'),
    ('kategorie:Berlin', 'de', 'Berlin'),
    ('Category:Berlin', 'de', 'Berlin'),
    # Another language's prefix is part of the name
    ('Kategorie:Berlin', 'en', 'Kategorie:Berlin'),
    ('Kategorie:Berlin', None, 'Kategorie:Berlin'),
    ('catégorie:fromage', 'fr', 'Fromage'),
    ('Категорія:Київська_Русь', 'ua', 'Київська Русь'),
    (parse.quote('Категорія:Київська_Русь'), 'ua', 'Київська Русь'),
    ('Category:日本の都道府県', 'ja', '日本の都道府県'),
    ('', 'en', ''),
    ('Category:', 'en', ''),
])
def test_names_are_normalised_as_wikipedia_does(name, language, expected):
    assert normalize_category(name, language) == expected


@pytest.mark.parametrize('name', ['Category:Computer_programming', 'computer  programming',
                                  'Category%3AComputer_programming', '100%'])
def test_normalising_twice_changes_nothing_more(name):
    once = normalize_category(name, 'en')

    assert normalize_category(once, 'en') == once


def test_only_one_prefix_is_stripped():
    # As on Wikipedia, where this is the page of a category named
    # 'Kategorie:Wartung', which the German dump has
    assert normalize_category('Kategorie:Kategorie:Wartung', 'de') == 'Kategorie:Wartung'


# --- lookups ------------------------------------------------------------------

class FakePipeline:

    def __init__(self, owner):
        self.owner = owner
        self.calls = []

    def smembers(self, key):
        self.calls.append(('smembers', key))

    def exists(self, *keys):
        self.calls.append(('exists',) + keys)

    def execute(self):
        self.owner.round_trips += 1
        return [getattr(self.owner, '_' + call[0])(*call[1:]) for call in self.calls]


class FakeRedis:
    """A Redis db holding a few categories, counting round-trips."""

    def __init__(self, relations, loaded=True, decode=False):
        self.connection_pool = SimpleNamespace(connection_kwargs={'db': 0})
        self.sets = {}
        self.decode = decode
        self.round_trips = 0
        self.flags = {'loaded-skos': b'1'} if loaded else {}

        for narrower, broader in relations:
            self.sets.setdefault('b:' + narrower, set()).add(broader)
            self.sets.setdefault('n:' + broader, set()).add(narrower)

    def _smembers(self, key):
        members = self.sets.get(key, set())
        return set(members) if self.decode else {member.encode('utf-8') for member in members}

    def _exists(self, *keys):
        return sum(key in self.sets for key in keys)

    def smembers(self, key):
        self.round_trips += 1
        return self._smembers(key)

    def exists(self, *keys):
        self.round_trips += 1
        return self._exists(*keys)

    def get(self, key):
        self.round_trips += 1
        return self.flags.get(key)

    def pipeline(self, transaction=True):
        return FakePipeline(self)


ENGLISH = [('Computer programming', 'Software engineering'),
           ('Debugging', 'Computer programming'),
           ('Software engineering', 'Engineering')]


@pytest.fixture
def english():
    client = FakeRedis(ENGLISH)
    return client, FastCat(db=client, language='en')


def test_a_name_as_fastcat_stores_it_is_one_command(english):
    client, f = english

    assert f.broader('Computer programming') == ['Software engineering']
    assert f.narrower('Computer programming') == ['Debugging']
    assert client.round_trips == 2


@pytest.mark.parametrize('name', ['Category:Computer_programming', 'Computer_programming',
                                  'computer programming', 'Category%3AComputer%20programming'])
def test_a_name_as_wikipedia_writes_it_is_found_in_one_round_trip(english, name):
    client, f = english

    assert f.broader(name) == ['Software engineering']
    assert f.narrower(name) == ['Debugging']
    assert client.round_trips == 2


def test_an_unknown_name_is_still_an_empty_list(english):
    _, f = english

    assert f.broader('No such category') == []
    assert f.narrower('category:no_such_category') == []


GERMAN = [('Kategorie:Wartung', 'Wikipedia:Wartung'),
          ('Wartung', 'Instandhaltung'),
          ('Kategorie:Region Augsburg', 'Bayern'),
          ('Region Augsburg', 'Schwaben')]


@pytest.fixture
def german():
    client = FakeRedis(GERMAN)
    return client, FastCat(db=client, language='de')


def test_a_stored_name_that_looks_unusual_still_matches_as_given(german):
    # The 2016 German dump has both of these
    _, f = german

    assert f.broader('Kategorie:Wartung') == ['Wikipedia:Wartung']
    assert f.broader('Wartung') == ['Instandhaltung']
    assert f.broader('Category:Wartung') == ['Instandhaltung']


def test_a_name_known_as_given_is_not_swapped_for_its_normalised_form(german):
    # 'Kategorie:Region Augsburg' has nothing below it, but it is a category,
    # so that is the answer, not what is below 'Region Augsburg'
    _, f = german

    assert f.narrower('Kategorie:Region Augsburg') == []
    assert f.narrower('Region Augsburg') == []
    assert f.narrower('Bayern') == ['Kategorie:Region Augsburg']


def test_an_estonian_name_with_two_spaces_is_kept_apart():
    client = FakeRedis([('Gröönimaa  geograafia', 'Gröönimaa'),
                        ('Gröönimaa geograafia', 'Põhja-Ameerika geograafia')])
    f = FastCat(db=client, language='et')

    assert f.broader('Gröönimaa  geograafia') == ['Gröönimaa']
    assert f.broader('Gröönimaa geograafia') == ['Põhja-Ameerika geograafia']
    assert f.broader('Kategooria:Gröönimaa_geograafia') == ['Põhja-Ameerika geograafia']


def test_the_languages_own_prefix_is_understood():
    f = FastCat(db=FakeRedis([('Fromage fermier', 'Fromage')]), language='fr')

    assert f.broader('Catégorie:Fromage_fermier') == ['Fromage']
    assert f.narrower('Category:Fromage') == ['Fromage fermier']


def test_a_client_answering_in_text_works_too():
    # redis.Redis(decode_responses=True) returns str, not bytes
    f = FastCat(db=FakeRedis(ENGLISH, decode=True), language='en')

    assert f.broader('Category:Debugging') == ['Computer programming']


# --- exists, in, is_loaded ----------------------------------------------------

@pytest.mark.parametrize('name, expected', [
    ('Computer programming', True),
    ('Debugging', True),            # nothing below it
    ('Engineering', True),          # nothing above it
    ('Category:Debugging', True),
    ('debugging', True),
    ('No such category', False),
    ('', False),
])
def test_exists_tells_a_category_from_no_category(english, name, expected):
    client, f = english

    assert f.exists(name) is expected
    assert (name in f) is expected
    assert client.round_trips == 2


def test_nothing_exists_and_nothing_is_loaded_in_an_empty_db():
    f = FastCat(db=FakeRedis([], loaded=False), language='en')

    assert f.is_loaded() is False
    assert f.exists('Computer programming') is False
    assert f.broader('Computer programming') == []


def test_a_loaded_db_says_so(english):
    _, f = english

    assert f.is_loaded() is True
