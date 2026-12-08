"""Offline checks on walking the category graph: ancestors(), descendants(),
path() and export() (#37).

Wikipedia's category graph is not a tree. A category can have several
broader ones, and cycles lead back to where a walk started, so each walk is
breadth-first with a record of what it has seen. It asks Redis for a whole
level at a time, one round-trip, rather than for one category at a time.
"""

import csv
import io
import os
import random
import xml.etree.ElementTree as ET
from collections import deque

import pytest

import fastcat.interface as interface
from fastcat import ExportResult
from fastcat.interface import FastCat

from fakes import FakeRedis

# Broader relations, as (narrower, broader). A is below B and C, which meet
# again at D, and E leads back down to A.
#
#        F
#        |
#        D
#       / \
#      B   C - E
#       \ /   /
#        A --'
GRAPH = [('A', 'B'), ('A', 'C'), ('B', 'D'), ('C', 'D'), ('C', 'E'), ('D', 'F'),
         ('E', 'A'), ('G', 'H')]


@pytest.fixture
def graph():
    client = FakeRedis(GRAPH)
    return client, FastCat(db=client, language='en')


# --- ancestors, descendants -----------------------------------------------------

def test_ancestors_come_with_their_distance_nearest_first(graph):
    _, f = graph

    found = f.ancestors('A')

    assert found == {'B': 1, 'C': 1, 'D': 2, 'E': 2, 'F': 3}
    assert list(found) == ['B', 'C', 'D', 'E', 'F']


def test_descendants_come_with_their_distance(graph):
    _, f = graph

    assert f.descendants('D') == {'B': 1, 'C': 1, 'A': 2, 'E': 3}
    assert f.descendants('A') == {'E': 1, 'C': 2}


def test_a_cycle_ends_the_walk_and_leaves_the_start_out(graph):
    # A -> C -> E -> A
    _, f = graph

    assert 'A' not in f.ancestors('A')
    assert f.ancestors('E') == {'A': 1, 'B': 2, 'C': 2, 'D': 3, 'F': 4}


@pytest.mark.parametrize('depth, expected', [
    (0, {}),
    (1, {'B': 1, 'C': 1}),
    (2, {'B': 1, 'C': 1, 'D': 2, 'E': 2}),
    (3, {'B': 1, 'C': 1, 'D': 2, 'E': 2, 'F': 3}),
    (10, {'B': 1, 'C': 1, 'D': 2, 'E': 2, 'F': 3}),
    (None, {'B': 1, 'C': 1, 'D': 2, 'E': 2, 'F': 3}),
])
def test_depth_limits_the_walk(graph, depth, expected):
    _, f = graph

    assert f.ancestors('A', depth=depth) == expected


def test_a_category_at_the_top_has_no_ancestors(graph):
    _, f = graph

    assert f.ancestors('F') == {}
    assert f.descendants('G') == {}


def test_an_unknown_category_has_neither(graph):
    _, f = graph

    assert f.ancestors('No such category') == {}
    assert f.descendants('No such category') == {}


@pytest.mark.parametrize('depth, error', [(-1, ValueError), (1.5, TypeError), ('2', TypeError)])
def test_a_depth_that_is_not_a_count_of_levels_is_refused(graph, depth, error):
    _, f = graph

    with pytest.raises(error):
        f.ancestors('A', depth=depth)


def test_each_level_is_one_round_trip(graph):
    client, f = graph

    f.ancestors('A')

    # Levels 1, 2 and 3, and the one that finds nothing more above F
    assert client.round_trips == 4


def test_a_level_wider_than_a_batch_takes_a_round_trip_per_batch(monkeypatch):
    client = FakeRedis([('Child {}'.format(n), 'Parent') for n in range(5)]
                       + [('Grandchild {}'.format(n), 'Child {}'.format(n)) for n in range(5)])
    f = FastCat(db=client, language='en')
    monkeypatch.setattr(interface, 'WALK_BATCH_SIZE', 2)

    found = f.descendants('Parent')

    assert found == {**{'Child {}'.format(n): 1 for n in range(5)},
                     **{'Grandchild {}'.format(n): 2 for n in range(5)}}
    # Parent, then 3 batches for each of the two levels below it
    assert client.round_trips == 1 + 3 + 3


ENGLISH = [('Computer programming', 'Software engineering'),
           ('Computer programming', 'Software development'),
           ('Software development', 'Software engineering'),
           ('Debugging', 'Computer programming'),
           ('Software engineering', 'Computing')]


@pytest.mark.parametrize('name', ['Computer programming', 'Category:Computer_programming',
                                  'computer programming', 'Category%3AComputer%20programming'])
def test_a_walk_takes_names_as_wikipedia_writes_them(name):
    f = FastCat(db=FakeRedis(ENGLISH), language='en')

    assert f.ancestors(name) == {'Software development': 1, 'Software engineering': 1,
                                 'Computing': 2}
    assert f.descendants(name) == {'Debugging': 1}


def test_a_walk_works_with_a_client_answering_in_text():
    f = FastCat(db=FakeRedis(ENGLISH, decode=True), language='en')

    assert f.ancestors('Debugging', depth=2) == {'Computer programming': 1,
                                                 'Software development': 2,
                                                 'Software engineering': 2}


def test_a_stored_name_that_looks_unusual_is_walked_from_as_given():
    f = FastCat(db=FakeRedis([('Kategorie:Wartung', 'Wikipedia:Wartung'),
                              ('Wartung', 'Instandhaltung')]), language='de')

    assert f.ancestors('Kategorie:Wartung') == {'Wikipedia:Wartung': 1}
    assert f.ancestors('Category:Wartung') == {'Instandhaltung': 1}


# --- path -----------------------------------------------------------------------

def test_path_is_the_shortest_chain_up(graph):
    _, f = graph

    assert f.path('A', 'F') == ['A', 'B', 'D', 'F']
    assert f.path('E', 'D') == ['E', 'A', 'B', 'D']
    assert f.path('A', 'E') == ['A', 'C', 'E']


def test_path_goes_up_only(graph):
    _, f = graph

    assert f.path('F', 'A') is None
    assert f.path('A', 'H') is None


def test_path_to_itself_is_the_category(graph):
    _, f = graph

    assert f.path('A', 'A') == ['A']
    assert f.path('Category:A', 'A') == ['A']
    assert f.path('Nowhere', 'Nowhere') is None


def test_path_from_or_to_an_unknown_category_is_none(graph):
    _, f = graph

    assert f.path('Nowhere', 'F') is None
    assert f.path('A', 'Nowhere') is None


def test_path_takes_names_as_wikipedia_writes_them():
    f = FastCat(db=FakeRedis(ENGLISH), language='en')

    assert f.path('Category:Debugging', 'computing') == [
        'Debugging', 'Computer programming', 'Software engineering', 'Computing']


def test_of_two_shortest_chains_path_gives_the_same_one_every_time(graph):
    # A -> B -> D and A -> C -> D are both shortest
    _, f = graph

    assert {tuple(f.path('A', 'D')) for _ in range(5)} == {('A', 'B', 'D')}


def _shortest_up(relations, start, end):
    """A plain breadth-first search, to check path() against."""
    above = {}
    for narrower, broader in relations:
        above.setdefault(narrower, set()).add(broader)

    distance = {start: 0}
    queue = deque([start])

    while queue:
        category = queue.popleft()
        for broader in above.get(category, ()):
            if broader not in distance:
                distance[broader] = distance[category] + 1
                queue.append(broader)

    return distance.get(end)


@pytest.mark.parametrize('seed', range(20))
def test_path_agrees_with_a_plain_search_on_random_graphs(seed):
    rng = random.Random(seed)
    names = ['C{}'.format(n) for n in range(40)]
    relations = {(rng.choice(names), rng.choice(names)) for _ in range(80)}
    relations = [(a, b) for a, b in relations if a != b]
    client = FakeRedis(relations)
    f = FastCat(db=client, language='en')

    for _ in range(30):
        start, end = rng.choice(names), rng.choice(names)
        chain = f.path(start, end)
        expected = _shortest_up(relations, start, end)

        if expected is None or (start == end and not client._exists('b:' + start, 'n:' + start)):
            assert chain is None
        else:
            assert chain[0] == start and chain[-1] == end
            assert len(chain) - 1 == expected
            assert all(b in f.broader(a) for a, b in zip(chain, chain[1:]))


# --- export ---------------------------------------------------------------------

def _read_csv(path):
    with open(path, newline='', encoding='utf-8') as handle:
        return list(csv.reader(handle))


def _read_graphml(path):
    ns = {'g': 'http://graphml.graphdrawing.org/xmlns'}
    graph = ET.parse(path).getroot().find('g:graph', ns)
    nodes = {}

    for node in graph.findall('g:node', ns):
        data = {item.get('key'): item.text for item in node.findall('g:data', ns)}
        nodes[node.get('id')] = (data['label'], int(data['distance']))

    edges = {(nodes[edge.get('source')][0], nodes[edge.get('target')][0])
             for edge in graph.findall('g:edge', ns)}
    return graph.get('edgedefault'), dict(nodes.values()), edges


def test_export_writes_the_relations_below_as_csv(graph, tmp_path):
    _, f = graph
    path = tmp_path / 'below-d.csv'

    result = f.export('D', path)

    assert result == ExportResult(file=str(path), format='csv', categories=5, relations=6)
    # Level by level, and alphabetical within one. The last link leads back
    # to C, from E, which the walk reached last.
    assert _read_csv(path) == [['narrower', 'broader'],
                               ['B', 'D'], ['C', 'D'], ['A', 'B'], ['A', 'C'], ['E', 'A'],
                               ['C', 'E']]


def test_export_writes_graphml_for_a_graphml_file(graph, tmp_path):
    _, f = graph
    path = tmp_path / 'below-d.graphml'

    result = f.export('Category:D', path)

    assert result.format == 'graphml'
    direction, nodes, edges = _read_graphml(path)
    assert direction == 'directed'
    assert nodes == {'D': 0, 'B': 1, 'C': 1, 'A': 2, 'E': 3}
    assert edges == {('B', 'D'), ('C', 'D'), ('A', 'B'), ('A', 'C'), ('E', 'A'), ('C', 'E')}


def test_export_goes_up_for_broader(graph, tmp_path):
    _, f = graph
    path = tmp_path / 'above-a.graphml'

    result = f.export('A', path, direction='broader', depth=2)

    _, nodes, edges = _read_graphml(path)
    assert nodes == {'A': 0, 'B': 1, 'C': 1, 'D': 2, 'E': 2}
    # Links are always narrower -> broader. Those from D and E, two levels
    # up, are not followed.
    assert edges == {('A', 'B'), ('A', 'C'), ('B', 'D'), ('C', 'D'), ('C', 'E')}
    assert (result.categories, result.relations) == (5, 5)


def test_export_to_depth_0_is_just_the_category(graph, tmp_path):
    _, f = graph

    f.export('D', tmp_path / 'd.graphml', depth=0)
    f.export('D', tmp_path / 'd.csv', depth=0)

    assert _read_graphml(tmp_path / 'd.graphml')[1:] == ({'D': 0}, set())
    assert _read_csv(tmp_path / 'd.csv') == [['narrower', 'broader']]


def test_export_to_an_open_file(graph):
    _, f = graph
    out = io.StringIO()

    result = f.export('B', out, format='csv')

    assert result == ExportResult(file=None, format='csv', categories=4, relations=4)
    assert out.getvalue() == 'narrower,broader\nA,B\nE,A\nC,E\nA,C\n'


def test_the_format_given_wins_over_the_extension(graph, tmp_path):
    _, f = graph

    f.export('B', tmp_path / 'b.txt', format='graphml')

    assert _read_graphml(tmp_path / 'b.txt')[1] == {'B': 0, 'A': 1, 'E': 2, 'C': 3}


@pytest.mark.parametrize('names', [
    [('Arts & crafts', 'Crafts <by type>'), ('"Quoted", with a comma', 'Crafts <by type>')],
])
def test_names_survive_both_formats(tmp_path, names):
    f = FastCat(db=FakeRedis(names), language='en')

    f.export('Crafts <by type>', tmp_path / 'out.graphml')
    f.export('Crafts <by type>', tmp_path / 'out.csv')

    assert _read_graphml(tmp_path / 'out.graphml')[2] == set(names)
    assert _read_csv(tmp_path / 'out.csv')[1:] == sorted([list(pair) for pair in names])


@pytest.mark.parametrize('kwargs', [{'format': 'json'}, {'direction': 'sideways'},
                                    {'depth': -1}])
def test_a_bad_argument_writes_nothing(graph, tmp_path, kwargs):
    client, f = graph

    with pytest.raises(ValueError):
        f.export('A', tmp_path / 'out.csv', **kwargs)

    assert os.listdir(tmp_path) == []
    assert client.round_trips == 0


def test_an_unknown_category_writes_nothing(graph, tmp_path):
    _, f = graph

    with pytest.raises(ValueError, match="'Nowhere' is not a category in Redis db 0"):
        f.export('Nowhere', tmp_path / 'out.csv')

    assert os.listdir(tmp_path) == []


def test_an_empty_db_says_so(tmp_path):
    f = FastCat(db=FakeRedis(loaded=False), language='en')

    with pytest.raises(ValueError, match='no language is loaded there'):
        f.export('Anything', tmp_path / 'out.csv')


def test_an_export_cut_short_leaves_no_file(graph, tmp_path):
    client, f = graph
    path = tmp_path / 'out.graphml'
    path.write_text('an earlier export')
    # The name check, then the first level of the walk, and no more
    client.fail(after=2)

    with pytest.raises(Exception, match='Connection reset'):
        f.export('D', path)

    assert os.listdir(tmp_path) == ['out.graphml']
    assert path.read_text() == 'an earlier export'


def test_an_export_replaces_an_earlier_one(graph, tmp_path):
    _, f = graph
    path = tmp_path / 'out.csv'
    path.write_text('an earlier export')

    f.export('B', path)

    assert _read_csv(path)[0] == ['narrower', 'broader']
    assert os.listdir(tmp_path) == ['out.csv']
