# OAI-PMH Harvester

Harvests OAI-PMH endpoints (NL-DIDL / MODS by default), loads the records into
PostgreSQL and checks the fields against configurable compliance rules. A
PySide6 GUI has three tabs: **Harvest**, **Statistics & query** and
**Compliance**. A command line (`cli.py`) does the same for cron jobs.

## Installation

Requirements: Python 3.10+ and PostgreSQL 13+.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
createdb oai_harvest
```

Set the database connection in `config/settings.yaml`, or set the
`HARVESTER_DSN` environment variable (for example
`postgresql://user:pass@localhost/oai_harvest`). The tables are created
automatically on start.

```bash
python main.py                    # GUI
python -m pytest tests            # offline tests (mapping, compliance, rate limiter)
```

### macOS app

`.venv/bin/python tools/make_app.py` builds **OAI-PMH Harvester.app** in the project
folder (or `--dest ~/Applications`). Start it with a double click or from the Dock:
it runs independently of any terminal (closing a terminal no longer stops a
harvest) and shows its own name and icon. Run the script again after moving the
project folder.

While harvesting, the Mac is kept awake (`keep_awake` in `settings.yaml`,
via `caffeinate`); closing the lid of a laptop still puts it to sleep unless an
external display is connected. A harvest interrupted by sleep or a shutdown is
resumed with *Start*.

Everything is logged to `data/logs/harvester.log` (rotating), including why the
program ended; output of the app goes to `data/logs/app-output.log`.

## Configuration files (`config/`)

| File | Contents |
| --- | --- |
| `settings.yaml` | data directory, database, threads, rate limit (3 requests / 15 s per host), retries, mapping per metadataPrefix |
| `endpoints.yaml` | the endpoints (name, base URL, set, metadataPrefix). Normally edited through the GUI. Not in Git; see `endpoints.example.yaml` |
| `mapping_nl_didl.yaml` | XPath mapping from NL-DIDL (DIDL + MODS) to the database columns |
| `mapping_oai_dc.yaml` | a simple mapping for `oai_dc` |
| `compliance.yaml` | compliance rules per publication type |

## Harvesting

* Each endpoint is harvested by one thread; up to `max_threads` endpoints run
  in parallel. Endpoints are queued interleaved by host, and all requests to
  one host share one rate limit, also when several sets of one repository are
  configured. Requests are spread evenly: the default of 3 requests per 15
  seconds means one request every 5 seconds.
* Failed requests (network errors, HTTP 429/5xx, invalid XML) are retried
  with exponential backoff (`Retry-After` is respected). The number of
  retries is shown in the GUI.
* Each response page is written to `data/<endpoint>/<run>_pNNNNN.xml`
  before the resumption token is stored in `data/<endpoint>/state.json`. A
  failed or stopped harvest is shown as *resumable*; *Harvest* or *Check new*
  continue with the stored resumption token. If the token has expired, the
  list is restarted.
* The Harvest tab has one **Start / Stop** button. It works on the selected
  endpoints, or on all enabled endpoints when none is selected, in the mode
  chosen next to it (right click an endpoint for the same actions per endpoint):
* **Harvest**: resume an unfinished harvest, otherwise harvest everything.
  **Check for new records**: harvest with `from=<last successful harvest>` (the
  `responseDate` of the first request of the last successful run, in the
  granularity of the repository). **Full re-harvest**: discard an unfinished
  harvest and start over.

## Processing

Every page is loaded into the database right after it is downloaded, by a
separate loader thread, so loading never delays the harvest requests
(`process_during_harvest` in `settings.yaml`, or *More ▾* in the GUI). Pages
that are still waiting can be loaded with *More ▾ → Load waiting files into the
database*. The pages of an endpoint are loaded in harvest order, one transaction
per page, followed by the compliance check of the publications on that page:

* `publications`: one row per `oai_identifier` (unique), with the mapped
  columns. Repeating values are concatenated with `"; "`.
* `authors` + `publication_authors`: an author is only reused for another
  publication when ORCID, DAI, ISNI and full name are all identical
  (case-insensitive; `key_mode: all` in the mapping). Role and affiliation are
  stored per publication on the cross table, with the author position.
* `files` + `publication_files`: unique on the URL.
* Records with `status="deleted"` are deleted from the database (cross table
  rows and compliance results cascade; authors and files that are no longer
  linked are removed).
* After processing, the page is moved into
  `data/<endpoint>/processed/processed_YYYYMMDD.zip`. Pages that are not valid
  XML go to `data/<endpoint>/failed/`.

New columns in a mapping file are added to the tables automatically (all
columns are `TEXT`). See the comments at the top of `mapping_nl_didl.yaml` for
the syntax (contexts, xpath fallbacks, transforms, composed fields, entity keys,
link fields).

The NL-DIDL mapping follows the structure described in the Edustandaard / SURF
DIDL-MODS agreements (top level item with `urn:nbn` and `dcterms:modified`;
sub items typed `descriptiveMetadata` with MODS, `objectFile` with access
rights, embargo date and the file URL, and `humanStartPage`; author DAIs
through `mods:extension/dai:daiList` linked by `@ID`/`@IDref`). Compare it
with the current version of the specification and with records from your
repositories, and adjust XPaths where your repositories differ.

## Compliance

`compliance.yaml` defines per publication type (the value of
`publications.publication_type`, e.g. `article`, `book`, `doctoralThesis`) and
per field:

* `level`: `required` / `recommended` / `optional` (a violation gives
  `error` / `warning` / `info`)
* `not_empty`: the field must have a value
* `pattern`: a regular expression (or a named pattern such as `isbn`, `issn`,
  `doi`, `orcid`, `w3cdtf`) every value must match
* `enum`: list of allowed values (or a named list)
* `min_occurs` / `max_occurs`: number of values

Rules under `"*"` apply to all types; a type can override or switch off (`~`)
a rule. Fields can be publication columns, `authors` / `files` (the number
linked) or `authors.<column>` / `files.<column>` (checked for every linked
author or file).

The results are stored in `compliance_results` (one row per publication and
field). The **Compliance** tab shows:

1. publications per repository and publication type (compliant / with warnings /
   with errors). The repository is the endpoint, or the namespace part of the
   `oai:identifier` (`oai:<repository>:<id>`).
2. per field the number of OK / info / warning / error results for the
   selected repository and type.

Clicking a count lists the publications, one page at a time (100–1000 per page),
so even lists of hundreds of thousands of publications stay fast. Clicking a column
header sorts the whole list (in the database, not only the page shown). *Export all
to Excel* writes every matching publication, in the background and with constant
memory use. A double click shows all fields of a publication.

## Insights

The **Insights** tab answers a number of questions for one repository (an endpoint,
or the repository part of the `oai:identifier`) and compares the answer with all
repositories. Each answer has a summary, one or two charts and a table that can be
exported to Excel; the charts can be saved as PNG.

| Question | How it is determined |
| --- | --- |
| Publications per year | year = first 4 digits of `date_issued`, stacked by `publication_type` |
| Publications with a file | open access = a file with `accessRights` OpenAccess and no embargo date in the future; embargoed = embargo date in the future; otherwise closed / restricted |
| Local identifier | URN:NBN (`urn_nbn`) and/or handle (`handle`, or a `hdl.handle.net` / `/handle/` URL) |
| Publisher DOIs per year | DOI of the publication, otherwise of its first file. The registration agency of each DOI prefix is looked up at doi.org (button in the tab, only prefixes are sent) and cached in `doi_prefixes`: Crossref, mEDRA, JaLC, … = publisher DOI; DataCite = repository / data DOI |
| ORCID | publications with at least one linked author with an ORCID |
| Top 100 journals | `host_title` of articles, contributions to periodicals, reviews and annotations of the last 5 years; titles are matched ignoring case, punctuation, `&`/`and` and a leading "The" |
| Licence: publication vs file | per publication with files: same licence, different, only on the publication, only on the file(s), none; cross table and list of differences |
| Duplicates by DOI | different records with the same DOI within a repository, and DOIs shared between repositories |
| Licences per year | publication level: `mods:accessCondition type="use and reproduction"`; file level: `dcterms:license` of the file. Creative Commons URLs get a short name, other URLs the label used at publication level |

After changing the mapping, use *More ▾ → Reload all harvested files* (or
`python cli.py reload`) to load the archived pages again with the new mapping.

## Duplicates

* **Copies of the same record** (one publication offered under several OAI
  identifiers, e.g. the `publications`, `openaire` and `openaire_cris_publications`
  views of Pure): every publication gets a `work_key` (first available of URN:NBN,
  handle, DOI; configurable as `deduplication: work_key: [...]` in `settings.yaml`).
  Within one endpoint the oldest record with a key is the original; the others get
  `duplicate_of` and are not counted in statistics, compliance and insights.
  Better still is to configure a set so that only one view is harvested; after
  setting it, right click the endpoint → *Remove records outside the configured
  set…*.
* **Different records with the same DOI**, within a repository or in several
  repositories: shown in *Insights → Duplicates by DOI*. For "all repositories" the
  option *Count shared publications once* counts a publication found in several
  repositories once (`cross_duplicate_of`). Records with the same DOI within one
  repository (e.g. chapters with the DOI of the book) are never merged.
* The links are kept up to date while loading, and rebuilt at start-up and with
  `python cli.py dedup`.
* Each endpoint is locked while it is harvested or loaded, so two programs (two
  GUI windows, or GUI and command line) never work on the same endpoint at once.

## Data contracts (ODCS)

`contracts/` holds draft data contracts in the
[Open Data Contract Standard v3.1.0](https://bitol-io.github.io/open-data-contract-standard/latest/),
the format of the [DURF data mesh architecture](https://github.com/durf-project/durf-data-mesh-architecture):

| Contract | What it describes |
| --- | --- |
| `harvester-database-v1` | The generic PostgreSQL database: every table and column, the quality rules (one SQL check per rule that must return 0, plus the exact rule in `customProperties.harvesterRule`), and per column its sources (`transformSourceObjects`) and the executable mapping per metadataPrefix (`customProperties.harvesterMappings`) |
| `harvester-input-nl-didl-v1` | The NL-DIDL/MODS fields the harvester reads (XPath per field) |
| `harvester-input-oai-dc-v1` | The same for simple Dublin Core |

They are generated from `config/mapping_*.yaml` and `config/compliance.yaml`; run
`.venv/bin/python tools/build_contracts.py` after changing those. ODCS has no
executable mapping and no rules per publication type, so those are carried in
`customProperties` (allowed by the standard; other tools ignore them). With
`datacontract-cli` installed, `datacontract test contracts/harvester-database-v1.odcs.yaml`
runs the SQL checks against the database.

## Command line

```bash
python cli.py list
python cli.py harvest --mode incremental        # all enabled endpoints
python cli.py harvest my_repository --mode full
python cli.py process
python cli.py reload                             # after a mapping change
python cli.py dedup                              # recompute duplicate links, show counts
python cli.py compliance
```
