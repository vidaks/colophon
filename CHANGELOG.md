# Changelog

All notable changes to this project are documented in this file. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed
- **Lost details:** A heal emptied the description, publisher, publication date, language, ASIN and categories when Hardcover had no value for them, also when the old value was right. Colophon now puts an old value back if the book's EPUB has the same one. A failed heal and `revert` now restore the publication date, ASIN and categories too.
- **Hardcover quota:** `maintain` and `resolve` looked up every unlocked book on every run, so an hourly schedule used about 4,700 of the 5,000 calls a day for a library with 196 such books. A book that needs no action is now looked up again only when its title or IDs change, or after 7 to 14 days. `--force` still checks every book.
- **Busy server:** The server runs one metadata refresh at a time and refuses another with a 409. Colophon recorded that as a failed heal. It now waits up to five minutes for the running refresh and then starts its own.
- **Corrupt EPUB:** `verify` ended in a traceback on a file with an unreadable page. The file now gets the verdict `unverifiable`.
- **Files left after a delete:** When the server removes a book's record but cannot delete its file, `dedup` now logs the book as deleted with the file left on disk, and the `maintain` summary names the error.
- **Outdated series verdicts:** `series-audit` checks a book again when its title, a lock or the spelling of its series name changes. `maintain --force` now covers the series audit.
- **Mail and push together:** `maintain --email --notify` mails every run and also pushes a noteworthy one. A failed push no longer stops the mail.
- **Revert:** The refresh that fills in a missing series name is now in the changelog, so `revert` can undo it. `revert --apply` exits 1 when a book could not be restored.

## [0.4.1] — 2026-12-25

### Fixed
- **Details of the previous book:** A heal that gives a book with an ISBN another Hardcover ID now clears the old subtitle, description, page count, publisher and Google ID first. The server keeps an old value when no provider has a new one. If the refresh fails, Colophon puts the old details back.
- **Hardcover slug:** `heal` with both `--isbn` and `--hcid` now writes the slug of that Hardcover book. Without `--slug`, the slug of the previous book stayed.

## [0.4.0] — 2026-12-25

### Added
- **Stronger model for hard matches:** With `COLOPHON_ESCALATION_MODEL` set, `resolve` asks a second model about each book the first one was unsure about, up to `COLOPHON_ESCALATION_DAILY` books a day (default 10). The model reads the EPUB's metadata, copyright page and opening pages and can search Hardcover. Its matches are only reported, with the `heal` command that applies each one, unless `COLOPHON_ESCALATION_APPLY=1`. Off by default.
- **Duplicate pruning:** `dedup --apply` deletes redundant copies and secondary files when `COLOPHON_ALLOW_DELETE=1`. `maintain` prunes only when `COLOPHON_MAINTAIN_DEDUP=1` is set as well. A deletion cannot be reverted.
- **Upcoming sequels:** `upcoming` tracks the volumes that are still to come in owned series and sends one notification when a volume reaches its release date.
- **Language check in `verify`:** With `COLOPHON_ALLOWED_LANGUAGES` set, a file whose text is in another language is a mismatch.
- **Books without an ISBN:** `heal` accepts a Hardcover ID alone. It then clears the stored ISBNs and is refused if the refreshed title does not match Hardcover's.
- **Model choice:** `COLOPHON_MODEL` selects the model that `resolve` and `verify` use.

### Changed
- **Python 3.11 or newer:** Python 3.9 and 3.10 no longer get security fixes, so Colophon does not support them. CI tests Python 3.11 to 3.15.
- **Adjudication model:** `resolve` and `verify` now use Claude Haiku 5.5 instead of Claude Haiku 4.5. It reports lower confidence for the same choice, so fewer matches pass the auto-apply threshold and more verifications return unverifiable. In a replay of 39 production prompts, no result passed a threshold that Haiku 4.5 had not passed.
- **Translated editions:** The ISBN of an edition in a language outside `COLOPHON_ALLOWED_LANGUAGES` is no longer used. The default is English, so set this variable for a library in another language. Otherwise a heal clears the ISBN of a book that has only translated editions on Hardcover.
- **Stuck books:** `resolve` also looks up the books that `enrich` marked as stuck. Its matches for them are only reported unless `COLOPHON_ESCALATION_APPLY=1`.
- **Series audit:** Repairs series names and numbers directly, and keeps a series that Hardcover does not link to the book.
- **Partial updates:** A metadata update keeps the fields, authors and tags it does not name.

### Fixed
- **Wrong book after a heal:** The server looks up a stored ISBN before the Hardcover ID, so a heal could fetch another work. Colophon now puts the old metadata back when a refresh returns another title, and clears the other book's details when a work has no ISBN.
- **ISBN of another book in a file:** An ebook of a collection can carry the ISBN of its first book. `resolve` and `verify` now compare that book's title with the file's before they rely on the ISBN.
- **False mismatches in `verify`:** Two Hardcover entries with the same title and author count as one book. An ISBN printed on the copyright page no longer proves a mismatch, and Danish and non-Latin text is accepted when its language is allowed.
- **Search with a series name in the title:** `resolve` finds a book whose title starts with the name of its series.
- **Quotes in metadata:** `heal` and `revert` no longer crash on a title, subtitle or series name with a double quote or backslash.
- **Dry run of `enrich`:** No longer writes to the SQLite database.
- **Long rate limits:** A Hardcover rate limit above 60 seconds ends the batch instead of blocking the run.

## [0.3.0] — 2026-10-06

### Added
- **Initial metadata enrichment with tracking:** Added the `enrich` command to request initial metadata lookups for newly imported books lacking a provider ID. Failed attempts are recorded in `store.enrich_state`. Books that repeatedly fail to match are marked as stuck and listed once in the daily summary report for manual review.
- **EPUB file inspection for low-confidence matches:** When online title search confidence falls below threshold, `resolve` can inspect local EPUB files to read OPF metadata identifiers and colophon copyright page text, improving match accuracy. Enabled by setting `COLOPHON_BOOKS_ROOT`.
- **Ebook verification command:** Added `verify` (`colophon/verify.py`), a read-only tool that verifies whether a downloaded ebook file matches a requested title or Hardcover identifier. Returns match, mismatch, or unverifiable status.

### Changed
- **Automated test execution in CI:** Added the `unittest` test suite step to GitHub Actions workflows across Python 3.9 through 3.12.
- **Storage path configuration:** Corrected handling of `COLOPHON_DB` and `COLOPHON_REPORTS` environment variables so configured paths override default locations. Consolidated report directory creation into a single helper.

### Fixed
- **Database connection management:** Fixed SQLite connection handling in `store.py` to close connections properly after commits, preventing open file descriptor leaks.
- **Authentication error handling:** Improved error messages for authentication and proxy handshake failures with the server API.
- **Deduplication documentation:** Corrected documentation in the README and changelog to clarify that Colophon only audits and reports duplicate books; it does not delete or merge records automatically.

## [0.2.0] — 2026-06-04

### Added
- **Consolidated maintenance command:** Added `maintain` to run backfill and resolve passes together with unified summary reporting and optional email dispatch.
- **Skip list for unresolvable books:** Books that fail to match online are recorded in a skip list to avoid repeated queries on subsequent runs. Entries refresh automatically if book titles or authors change, or when using `--force`.

### Changed
- Summary reports now display cached unresolvable entries alongside manual command suggestions.

## [0.1.0] — 2026-06-03

### Added
- Initial public release.
- **Backfill:** Updates books with valid provider IDs but missing ISBNs, locking the identity and refreshing metadata.
- **Resolve:** Automated identification of misidentified books using Hardcover search and language model adjudication.
- **Series audit:** Compares series titles and volume numbers against Hardcover data and updates discrepancies.
- **Duplicate audit:** Scans for duplicate book entries and recommends preferred copies based on file size and import date.
- **Oversight:** Weekly changelog analysis reporting repeated updates or elevated error rates.
- Reversible SQLite change logging, dry-run mode by default, and safety checks verifying server file settings.

[Unreleased]: https://github.com/vidaks/colophon/compare/v0.4.1...HEAD
[0.4.1]: https://github.com/vidaks/colophon/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/vidaks/colophon/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/vidaks/colophon/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/vidaks/colophon/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/vidaks/colophon/releases/tag/v0.1.0
