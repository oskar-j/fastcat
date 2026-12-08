# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`fastcat` is a small Python 3 library that loads DBpedia's SKOS category dumps (derived from Wikipedia MySQL dumps) into a local Redis instance so broader/narrower category lookups can be done locally instead of hitting the Wikipedia API. It is a fork of [edsu/fastcat](https://github.com/edsu/fastcat), ported to Python 3 with multi-language support.

## Commands

`src/` layout, PEP 621 metadata in `pyproject.toml`, Python >= 3.11 (3.10 was dropped once it reached end of life, #32; `ExceptionGroup`, `add_note()` and `X | None` annotations are fair game).

```
uv sync && uv run pytest                     # uv path: installs from uv.lock
pip install -e '.[dev]' && pytest            # pip path
pytest tests/test_names.py::test_percent_encoding_is_decoded   # one test
uv run fastcat status                        # the command (#38); python -m fastcat does the same
```

Dev dependencies are declared **twice** in `pyproject.toml` — as the `dev` extra (pip) and as the `dev` dependency group (uv installs it by default). Changing one means changing the other, then re-running `uv lock`; CI's `uv` job runs `uv lock --check` and fails if `uv.lock` drifts from `pyproject.toml`.

Anything touching Redis or DBpedia is marked `integration` and skipped unless opted in:

```
docker compose up -d redis                   # dockerized Redis on localhost:6379
pytest --run-integration                     # very slow: ~40 MB download per language
pytest --run-integration "tests/test_categories.py::test_broader[pl]"   # one language
```

Integration runs are slow the first time because `FastCat.load()` downloads a bz2 SKOS dump per language (~45 MB for English) and inserts every triple into Redis; later runs short-circuit on the `loaded-skos` key. Since 0.2.4 `load()` pipelines its writes (`batch_size`, default 10000) and streams the dump instead of `readlines()`-ing it, so English takes ~58s and ~58 MB rather than minutes and 1.26 GB — keep both properties in mind before touching that loop (`FastCat._insert()`). `docker compose run --rm fastcat pytest` runs the suite inside a container instead (`FASTCAT_REDIS_HOST`/`FASTCAT_REDIS_PORT` point fastcat at the Redis service). `sample.py` is a scratch script for manual end-to-end checks.

Downloads come from `src/fastcat/engines.py`. `wiki-archive` (the default) pulls DBpedia's archived **2016-10** release at `downloads.dbpedia.org/2016-10/core-i18n/<mapping>/skos_categories_<mapping>.ttl.bz2` — stable URLs, but the categories stop at 2016. `databus` resolves the newest version of the Databus artifact `dbpedia/generic/categories`, then asks the Databus SPARQL endpoint for the part with `dcv:lang=<mapping>` and `dcv:tag=skos`, and verifies the published sha256 after downloading. Metadata fetches are cached per process and retried 3x, `IncompleteRead` included. The version's JSON-LD document is only the fallback: since late 2026 the Databus cuts it off at ~65 KB of 384 KB, which broke the engine for every language (#26). The two engines are different Wikipedia snapshots, so `load()` records `loaded-engine` in the db and refuses to load one on top of the other; data written before 0.3.0 counts as wiki-archive. The old `current/` tree returns 404 for everything, which is what broke `load()` before 0.2.3 (#14).

`README.md` doubles as the PyPI long description, so images in it need absolute URLs (`raw.githubusercontent.com/oskar-j/fastcat/master/...`); PyPI cannot resolve relative paths and strips `<source>`, so it always shows the light banner. `docs/banner-{light,dark}.svg` are drawn by `tools/make_banner.py` from real fastcat output (the English wiki-archive data loaded into db 0 of the Redis that `FASTCAT_REDIS_*` points at) and are byte-identical on re-runs. The generator is **local-only and gitignored**: the banners are committed, the script is not, so it may be missing from a fresh clone. Every example in the README was checked against a real Redis; re-run them if the data or the API changes.

There is no linter configured. CI is GitHub Actions (`.github/workflows/tests.yml`): unit tests on 3.11-3.14, a `python -m build` + `twine check` job that also installs the wheel and runs the `fastcat` command, and a manual-only integration job.

**Releasing is automatic**: `.github/workflows/publish.yml` runs on every push to `master` and publishes to PyPI via trusted publishing (OIDC, `pypi` environment — no stored token), then tags the commit and cuts a GitHub release. It reads the version from `pyproject.toml` and skips the whole pipeline if that version is already on PyPI, so bumping `version` in `pyproject.toml` (plus a `CHANGELOG.md` entry) *is* the release action. Never `twine upload` by hand.

## Architecture

Seven modules under `fastcat/` (`interface`, `store`, `paths`, `engines`, `lang`, `utils`, and `cli` for the `fastcat` command, which `__main__.py` also runs), with `FastCat` (in `interface.py`) as the single public entry point re-exported by `__init__.py`.

**Redis db slot per language.** Redis exposes 16 numbered databases, so fastcat stores each language in its own db index — hence the hard cap of 16 languages, which the 16 supported since 0.4.0 fill exactly. `save_settings()` refuses a slot past 15 (`store.REDIS_DBS`) rather than hand out one Redis would reject; more languages need #39 (one db for all). The language→slot map lives in a module-global dict in `store.py`, pickled to `redis_ids.pickle` in the data directory (see below). The autouse `isolated_files` fixture in `tests/conftest.py` points that directory at `tmp_path` for every unit test, and `isolated_store` resets the dict, so tests don't clobber real slot assignments. `en` is always slot 0. `store.load_settings()` must run before slot lookups (the `FastCat.__init__` does this); `save_settings()` allocates the next free slot and re-pickles. `get_slot()` raises `ValueError` for an unknown language, and callers treat that as "allocate a new slot".

**Data model.** Keys are `b:<category>` (set of broader categories) and `n:<category>` (set of narrower ones), written as a pair for every `skos:core#broader` triple. `loaded-skos` is a per-db sentinel meaning "this language is populated", which the public `is_loaded()` checks (it replaced `_is_loaded(language)`, which ignored its argument). `loaded-engine` and `loaded-language` record what filled the db, and `load()` refuses a different engine or language on top; a db loaded before 0.3.3 has no `loaded-language` and is trusted as it is.

**Adding a language** (since 0.4.0, #35) takes:
1. `src/fastcat/lang.py` — an entry in `available_languages` (`id` = ISO 639-1, `locales`, `alternate` = ISO 639-2/B, `wikipedia_mapping` = DBpedia subdomain, `category_prefix` = the translated namespace such as `Catégorie:`). Check the prefix in both engines' dumps: they write it unencoded, and every broader relation in them uses it.
2. `tests/language_cases.py` — a `LanguageCase` with a known broader/narrower pair, which drives the parametrized integration tests. Pick one that holds in both the 2016 and the 2022 dump.
3. `tests/test_names.py` — a URL case; `test_every_supported_language_has_a_name_case` fails without one. Also the name in `tests/test_store.py`'s `NAMES`.

`_name()` is a lookup in `_CATEGORY_URI_PREFIXES` (built from `lang.category_uri_prefix()`; English alone has no subdomain) plus `startswith`, since it runs twice per relation. A URI with another prefix gives `None` and the relation is skipped; if a dump yields no relation at all, `_insert()` raises `RuntimeError` rather than mark an empty db loaded, which is what a wrong prefix looks like.

An object's language is `FastCat.language` (the resolved id; `en` by default), set by the constructor and `switch_language()`, and it holds even for a caller's own client (`db=`), whatever db that points at (#23). With such a client and no `language=`, it is `None` and `_language_id()` falls back to the slot store, as before. `switch_language()` builds its new client from the current one's connection pool (`_client_on()`), so the server and its settings carry over to the new db (#28).

`utils.normalize_language()` maps any of the four forms (id, locale, ISO 639-2, DBpedia code) down to the `id`; it returns `None` for unknown input rather than raising. `utils.resolve_language()` is the raising version, and `FastCat()`, `switch_language()` and `load(language=...)` all go through it before touching the slot store or Redis. `store.save_settings()` also refuses anything that isn't a supported id: before #22 an unknown code reached it as `None` and was pickled with a db of its own.

**English is no longer a special case** (it was before 0.2.3). Archived dumps are 3-term n-triples for every language, opening with a `# started ...` header line; `load()` tries `ntriple_pattern` then `ntriple_pattern_wide`, so the quad `.tql` flavour still parses if a future engine serves it.

**`id` and `wikipedia_mapping` are not always the same.** Ukrainian is `id='ua'` (the key used in the pickle and by callers) but `wikipedia_mapping='uk'` (the DBpedia subdomain and the actual ISO code). Callers may pass `uk`, which normalises to `ua`; do not rename the id, since it keys existing pickles and Redis dbs. So `store.language_info()` looks pycountry up by `wikipedia_mapping`, not the id. It used to fall back to searching pycountry's *countries*, which reported Ukrainian as "Ukraine" (#30).

**Where files live (#33).** `src/fastcat/paths.py` decides: `FASTCAT_DATA_DIR`, read on every call, else the user cache directory (`~/.cache/fastcat`, `~/Library/Caches/fastcat`, `%LOCALAPPDATA%\fastcat\Cache`). Nothing is created until a file is written (`paths.ensure_data_dir()` in `_download()` and `store._write()`): `import fastcat` used to create `data/` and `settings/` inside the package, which crashed a read-only install. Up to 0.3.5 files lived there. 0.3.6 moved them; since 0.4.0 `FastCat()` only warns, once per process (`_warn_about_legacy_files_once()`, from `paths.legacy_files()`), and says the mapping is being ignored if there is none in the data directory. `paths.LEGACY_DIR` is the package directory; the conftest fixture points it at an empty tmp dir, so unit tests never see the developer's leftovers (integration runs from a checkout that still has `src/fastcat/data/` do warn).

Downloads land in `<data dir>/skos-<engine>-<lang>.nt.bz2`. `load()` uses any file at that path as it is, so `_download()` writes to a `<name>.<random>.part` file and `os.replace()`s it into place only once complete (the `Content-Length`) and checksum-verified, removing it on any failure, Ctrl-C included (#27). A cached dump that still turns out damaged while loading raises `DamagedDumpError` from `_insert()`, and `load()` deletes it once the file is closed.

**Lookups take names as Wikipedia writes them (#36).** `broader()`, `narrower()` and `exists()` (also `in`) normalise a name with `utils.normalize_category()`: percent-decoded, underscores and runs of whitespace to one space, one `Category:` or language prefix stripped case-insensitively, first letter upper-cased. The stored form is unchanged, and the name as given still wins: real dumps hold a few names that normalising would change (`Kategorie:Wartung` in de/pt/ru/ua, double spaces in the Databus et dump), so `_members()` does one SMEMBERS when the name is already normalised and otherwise one pipeline of SMEMBERS(as given) + EXISTS(as given) + SMEMBERS(normalised), using the normalised answer only if the given name is no category. Keep `broader()` at one round-trip; it is the hot path. The walks (#37) normalise only their starting name (`_stored_name()`), since every name Redis returns is already stored form.

**Logging, not printing (#34).** Modules log to `logging.getLogger(__name__)`, children of `fastcat`, which `__init__.py` gives a `NullHandler` so nothing reaches stderr unless the app configures logging. Nothing in the library may `print()` except `utils.print_progress_bar()`, which draws on stderr, and by default (`progress_bar=None`, `utils.wants_progress_bar()`) only on a tty or an `ipykernel` stream. Nothing logs per relation in `_insert()` except the rare skipped one; it runs ~3 million times for English. `load()` returns a `LoadResult` dataclass. `verbose` is deprecated: it warns, and `_verbose_output()` temporarily attaches a stdout handler to the `fastcat` logger so old callers still see messages. `_db_index()` returns `None` for a duck-typed client without a `connection_pool`.

**Walks (#37).** `ancestors()`, `descendants()` and `export()` go through `_walk()`, a breadth-first walk that fetches a whole level's `b:`/`n:` sets in one pipeline (split at `WALK_BATCH_SIZE`, 10000) and sorts what it finds, so the same walk always comes out the same. A visited set ends cycles; Wikipedia's graph is full of them, so in English the walk down from most categories reaches ~1.1M of the 1.3M categories (~11s) without a `depth`, while the walk up reaches ~10k over at most 48 levels. `path()` searches both ways at once (up along `b:` from `start`, down along `n:` from `end`), a whole level at a time on the side with the smaller frontier, and stops at the first category both have reached: with whole levels that one is always on a shortest chain. `export()` streams as it walks, writing each GraphML node before the first edge that needs it; GraphML node ids are `n0`, `n1`, ... (ids cannot hold spaces) with the name as the `label` data key. A path target gets a `.part` file first, `os.replace()`d once complete, as for downloads.

**The command line (#38).** `cli.py`, argparse only, declared in `[project.scripts]`. `cli._client(args, db)` is the one place it makes a Redis client, which `tests/fakes.py`'s `FakeServer` stands in for. Lookups never give a language a db (no `store.save_settings()`, unlike `FastCat(language=...)`); only `load` does. Output is one item per line on stdout, and `main()` adds a stderr handler to the `fastcat` logger for the call and removes it again. Exit status: 0, 1 with a `fastcat: ...` message when there is nothing to show or the library raises `ValueError`/`RuntimeError`/`OSError`/a Redis error, 2 for argparse, 130 for Ctrl-C; a closed stdout pipe ends it quietly.

**HTTP errors are closed (#44).** An `HTTPError` holds the response and its connection, so `_download()` and `engines._fetch()` call `.close()` on it before raising or retrying. `_fetch()` retries 5xx, 408 and 429 but gives up on any other 4xx at once. `pyproject.toml` turns `ResourceWarning` (and pytest's unraisable-exception warning, which is how one from garbage collection arrives) into errors, so a leaked file or connection fails the test that leaks it.
