# Knowledge provenance and catalog relationships

Knowledge records may include `provenance`. It records reference metadata only;
the theoremgate never fetches, indexes, or stores a source body's contents.

`provenance` is either omitted (for legacy records) or contains these required
fields:

- `source_url`: an HTTPS reference URL without credentials, fragments, raw
  whitespace, control characters, or backslashes.
- `source_version`: nonblank text up to 120 characters.
- `owner`: an identifier naming the accountable source owner.
- `repositories`: one to 32 registered repository names.

Optional fields are `next_review_at` (a finite positive timestamp or `null`),
`supersedes` and `conflicts_with` (up to 16 canonical knowledge IDs each), and
`reuse` (up to 16 records). A reuse record contains an HTTPS `repository_url`,
a full 40- or 64-character lowercase SHA `revision`, one to 32 relative `paths`,
and nonblank `concept` and `limitations` text. Supersession and conflict links
cannot dangle or self-reference; supersession links cannot form a cycle.

Catalog entries may include `relationships` with optional `repositories`,
`dependencies`, and `knowledge` lists, each capped at 32 items. Repositories
must be registered. Dependencies must name existing catalog entries and cannot
self-reference or form a cycle. Linked knowledge must exist and be both
`published` and `org` visible. These relationship checks run in the same SQLite
write transaction as the save, so a concurrent edit cannot leave a dangling
reference. Catalog ownership and knowledge publication permissions remain
unchanged.

Missing provenance and relationships remain readable for backwards compatibility.
They are not evidence of verification or publication beyond each record's normal
status and visibility.
