# Colophon

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)
[![CI](https://github.com/vidaks/colophon/actions/workflows/ci.yml/badge.svg)](https://github.com/vidaks/colophon/actions/workflows/ci.yml)

Colophon is an automated metadata tool for ebook servers in the [Booklore](https://github.com/booklore-app/booklore) family, including the grimmory/Edda fork. It finds books with incorrect or missing metadata, resolves their canonical identity on [Hardcover](https://hardcover.app), and locks the verified fields so the server can refresh title, author, series, and cover art.

Colophon is built to run unattended on a schedule. It never changes the content of book files, logs the changes it makes in a local SQLite database, and can revert them. For ambiguous titles, `resolve` uses a small language model to choose among real Hardcover search results.

All commands run in dry-run mode by default. Changes are written only when you pass the `--apply` flag.

---

## Why it exists

Ebook managers often import files with incomplete or inaccurate embedded metadata. An import may have a missing ISBN, a foreign edition, or an ASIN listed as a title. Fixing individual text fields by hand takes time, and the next metadata sync can undo it. Colophon corrects the identity of the book instead, and locks it, so the server fetches the right details and later library scans keep them.

## Features

- **Backfill:** Finds books that already have a Hardcover ID but lack a valid ISBN. It fetches the canonical ISBN, locks the record, and triggers a refresh.
- **Enrich:** Triggers initial metadata lookups for newly imported books that lack a provider ID. Books that fail to match after several attempts are marked as stuck and listed once in the `maintain` summary for manual review.
- **Resolve:** Finds books whose title disagrees with the current Hardcover match, and the books that `enrich` marked as stuck. It searches Hardcover, and a language model selects the correct book from the results. A match is applied only at a confidence of 0.9 or higher (`--min-conf`). Matches for stuck books are only reported unless `COLOPHON_ESCALATION_APPLY=1`.
- **Stronger model for `resolve` (optional):** With `COLOPHON_ESCALATION_MODEL` set, a stronger model gets the books that stay below the threshold. It reads the metadata, copyright page and opening pages of the EPUB and can run up to six Hardcover searches. A proposal counts as confirmed when its title and author agree with the library entry or the file's own metadata, or when both models chose the same book and its title is close to the library's. Without `COLOPHON_ESCALATION_APPLY=1`, proposals are only reported, with the `heal` command that applies each one. The model gets one question per book until the title or author changes, and `resolve --force` asks again.
- **Series audit:** Compares series names and volume numbers with Hardcover. It corrects missing or mismatched numbers, changes unlocked variant and alternate series names to Hardcover's featured series, and refreshes a locked record whose title is out of date when its series and number agree with Hardcover. A series that Hardcover does not link to the book is reported and kept.
- **Duplicate cleanup (`dedup`):** Groups duplicate copies across formats and editions and keeps the copy with reading progress, or else the best format and largest file. Copies in different languages or with different volume numbers are kept, and so is any copy with reading data or on a shelf. A secondary file is redundant only when its name has the same title and numbers as the primary file. Pruning needs `--apply` and `COLOPHON_ALLOW_DELETE=1`.
- **Upcoming sequels (`upcoming`):** Checks each owned series on Hardcover at most once a day, tracks the volumes that are still to come, and sends one notification via `COLOPHON_NOTIFY_CMD` when a tracked sequel reaches its release date.
- **Verify:** Checks whether a downloaded ebook file is the requested book. It prints a JSON verdict and exits with 0 (match), 3 (mismatch) or 4 (unverifiable).
- **Oversight:** Inspects the changelog of the last seven days for repeated updates to the same book and for errors. With `--email`, it sends a mail only when it finds something.

## How it works

Booklore-based servers match book editions by ISBN and retrieve details from an external provider when refreshed. Colophon uses this to fix metadata in two steps:

1. Send a `PUT /books/{id}/metadata` request to set the ISBN-13 and Hardcover IDs, and lock those fields.
2. Trigger a metadata refresh with the `REPLACE_ALL` mode and cover refresh enabled.

The server then fills in all remaining metadata from the locked edition.

When Hardcover has no ISBN for a work, or only ISBNs of editions in a language that is not allowed, Colophon clears the stored ISBNs and locks them empty, because the server looks up a stored ISBN before the Hardcover ID. The refresh then uses only Hardcover, because other providers would search by title and can return a different book.

When a book gets another Hardcover ID or loses its ISBN, Colophon also clears the old subtitle, description, page count, publisher and Google ID, because the server keeps an old value that Hardcover cannot replace. It keeps locked fields, and puts the old values back if the refresh fails. If the description, publisher, publication date, language, ASIN or categories are empty after the refresh, Colophon puts back each old value that the book's EPUB also has. This needs `COLOPHON_BOOKS_ROOT`. If a refresh from `resolve` or `series-audit` brings back a different title than expected, Colophon restores the recorded title, description, series and identifiers and logs the update as failed.

## Requirements

- A running Booklore-family server (such as the grimmory/Edda fork) with an accessible REST API that issues admin tokens for a `Remote-User` header.
- The server's MariaDB in a Podman container on the same host. Colophon reads it with `podman exec`, through `sudo` when it does not run as root.
- A [Hardcover](https://hardcover.app) API key.
- Python 3.11 or newer. Uses the standard library only, with no third-party runtime dependencies.
- *(For `resolve`, and for `verify` when the file has no usable ISBN)* An [Anthropic](https://www.anthropic.com) API key, or the `claude` command-line tool.

## Installation

Install using `pipx` or `pip`:

```bash
pipx install git+https://github.com/vidaks/colophon
```

You can also run Colophon directly from a cloned repository without installing dependencies:

```bash
git clone https://github.com/vidaks/colophon
cd colophon
python3 -m colophon.cli --help
```

## Configuration

Colophon reads its settings from environment variables and does not load a `.env` file itself. Copy `.env.example` to `.env`, fill it in, and have your service manager load it, for example with `EnvironmentFile=` in a systemd unit:

| Variable | Description |
|---|---|
| `GRIMMORY_URL` | Base URL of the book server API (default: `http://localhost:6060/api/v1`) |
| `COLOPHON_ADMIN_USER` / `COLOPHON_ADMIN_GROUP` | Admin username and group used for authentication |
| `COLOPHON_PROXY_AUTH_SECRET` | Shared secret sent as `X-Edda-Proxy-Auth`, for a server that requires it (unset by default) |
| `COLOPHON_DB_CONTAINER`, `COLOPHON_DB_NAME` | Podman container and name of the server database (default: `grimmory-db`, `grimmory`) |
| `COLOPHON_HARDCOVER_KEY` | Hardcover API key (`HARDCOVER_API_KEY` is read when this is unset) |
| `COLOPHON_HARDCOVER_QUERY_CMD` | Used when no key is set: a command that takes a GraphQL query on stdin and prints the JSON response |
| `ANTHROPIC_API_KEY` | Anthropic API key for candidate resolution (optional if using `claude` CLI) |
| `COLOPHON_MODEL` | Model used for candidate adjudication (default: `claude-haiku-5-5`) |
| `COLOPHON_ESCALATION_MODEL` | Stronger model for books that `COLOPHON_MODEL` cannot place, for example `claude-opus-5-6`. Needs `ANTHROPIC_API_KEY` (unset by default, which turns this off) |
| `COLOPHON_ESCALATION_APPLY` | Set to `1` to let `resolve --apply` and `maintain --apply` write the stronger model's confirmed proposals and the certain ones for stuck books (disabled by default) |
| `COLOPHON_ESCALATION_DAILY` | Maximum number of books per day that the stronger model is asked about (default: `10`) |
| `COLOPHON_DB`, `COLOPHON_REPORTS` | Storage paths for the SQLite changelog and generated reports (default: the checkout, or `~/.local/state/colophon/` for an installed package) |
| `COLOPHON_RESOLVE_RETRY_DAYS` | Number of days before retrying previously unmatched books (default: `0`, only when the title or author changes) |
| `COLOPHON_BOOKS_ROOT` | Host path to the ebook library. When set, `resolve` can inspect local EPUB files for metadata if online matching confidence is low, and a heal keeps the old details that the EPUB confirms |
| `COLOPHON_BOOKSTORE_URL` | Public web address of the book server. Used to generate links to books in summary reports |
| `COLOPHON_ENRICH_STUCK_AFTER` | Number of failed match attempts before marking an import as stuck (default: `6`) |
| `COLOPHON_ALLOWED_LANGUAGES` | Comma-separated ISO language codes allowed by `verify` prose detection and for Hardcover editions (default for editions: `en`). A translated edition in another language is not used, so set this for a library in another language |
| `COLOPHON_ALLOW_DELETE` | Set to `1` to let Colophon delete books and files (disabled by default) |
| `COLOPHON_MAINTAIN_DEDUP` | Set to `1` together with `COLOPHON_ALLOW_DELETE` to let `maintain --apply` prune duplicates (disabled by default) |
| `COLOPHON_RATE_SLEEP` | Seconds between Hardcover lookups in the audits (default: `1.05`) |
| `COLOPHON_SERIES_VERDICT_TTL_DAYS` | Maximum age in days of a cached `series-audit` verdict (default: `14`) |
| `COLOPHON_NOTIFY_CMD` | Command for `maintain --notify` and `upcoming`. It gets the title as its last argument and the body on stdin |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `OVERSIGHT_TO` | SMTP server settings and recipient address for status emails (default port: `587`, STARTTLS required) |

## Usage

Run any command with `--help` to inspect its options:

```bash
python3 -m colophon.cli --help
```

Common commands:

```bash
# Verify that server settings prevent direct file modifications
python3 -m colophon.cli precheck

# Report on the metadata of the whole library (read-only)
python3 -m colophon.cli audit

# Preview missing and broken ISBN fixes (dry-run)
python3 -m colophon.cli backfill

# Apply ISBN fixes to the server
python3 -m colophon.cli backfill --apply

# Request initial metadata lookup for newly imported books
python3 -m colophon.cli enrich --apply

# Resolve misidentified books using Hardcover search and LLM adjudication
python3 -m colophon.cli resolve --apply

# Correct one book by hand (without --isbn, the stored ISBNs are cleared and locked empty)
python3 -m colophon.cli heal <book_id> --hcid <hardcover_id> --isbn <isbn> --apply

# Audit series names and volume numbers against Hardcover
python3 -m colophon.cli series-audit

# Run backfill, resolve, series-audit and upcoming in one pass and email the summary
# (dedup is included in a dry run, or with COLOPHON_ALLOW_DELETE=1 and COLOPHON_MAINTAIN_DEDUP=1)
python3 -m colophon.cli maintain --apply --email

# Review recent changelog entries for errors or repeated updates
python3 -m colophon.cli oversight --days 7

# View recent metadata changes
python3 -m colophon.cli log

# Revert metadata changes made in a specific run
python3 -m colophon.cli revert <run_id> --apply
```

## Safety

- **Original files remain untouched:** Before writing any changes, Colophon verifies that the server settings for saving metadata to original files and moving files into library folder patterns are turned off. If either setting is enabled, Colophon aborts. All metadata updates affect only the server database and cache. Only `dedup` deletes files, and only when you enable it.
- **Audit log and rollback:** Metadata updates are recorded in a local SQLite changelog. You can inspect them with `log` and undo them with `revert`, apart from the exceptions below.
- **Restricted matching:** The language model can only choose among books that a Hardcover search returned. If match confidence is below the threshold, Colophon makes no changes. `verify` never uses the stronger model.
- **Rate limiting and error limits:** Colophon paces its Hardcover queries, and `backfill`, `resolve` and `series-audit` stop after repeated errors.

Keep two considerations in mind:

1. **What `revert` cannot undo:** The `enrich` command only asks the server to fill empty fields. Its refreshes are not in the changelog, so `revert` cannot undo them. The `series-audit` refresh that fills in a missing series name is in the changelog, but `revert` empties only the fields that the changelog holds. Filled-in authors and tags, for example, stay. Books and files that `dedup` deletes cannot be restored either.
2. **Third-party data:** `resolve` and `verify` send book titles and author names to Hardcover and Anthropic. For an uncertain match they also send the EPUB's copyright page to Anthropic, and with `COLOPHON_ESCALATION_MODEL` set `resolve` sends the opening pages as well (up to 6,000 characters). `maintain` runs `resolve`. The other commands send only Hardcover IDs to Hardcover, but every refresh, also the one that `enrich` starts, makes the book server query its own metadata providers. Do not run `resolve`, `verify` or `maintain` on books whose titles you do not wish to send to external APIs.

## Architecture and Portability

All interactions with the book server live in `colophon/grimmory.py`: authentication, metadata updates, and database queries. To support another book manager, implement that module for its API and database.

## Contributing

Contributions and issue reports are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) for details. Report security concerns according to [SECURITY.md](SECURITY.md).

## License

This project is licensed under the [MIT License](LICENSE). Colophon is an independent program that communicates with book servers over their network APIs; it is not a derivative work of Booklore or Edda.

