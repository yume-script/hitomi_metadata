# Hitomi.la Metadata Enrichment for BookOasis

BookOasis `BaseMetadataProvider` plug-in that starts with Hitomi.la and fills missing metadata from E-Hentai, DLsite, Doujinshi.info, MangaDex, and AniList.

- Plugin ID: `yume-script.hitomi_metadata`
- Folder/module: `hitomi_metadata/hitomi_metadata.py`
- Entry class: `HitomiMetadataProvider`
- Version: `4.1.0`
- No BookOasis API URL, administrator username, administrator password, or external account token is required.

## Sources and scope

| Source | Query method | Typical metadata |
|---|---|---|
| Hitomi.la | Gallery ID or gallery URL | title, Japanese title, artists, groups, tags, page/image metadata, thumbnail |
| E-Hentai | Public search page then `gdata` API | title, Japanese title, category, artist/group tags, thumbnail, page count |
| DLsite | Public catalogue search/product JSON | title, authors, circle/publisher, release date, genres, cover, page count |
| Doujinshi.info | Public `/v1/search` and `/v1/book/{slug}` GET endpoints | Japanese/romaji/English titles, artist/circle tags, release date, cover, pages |
| MangaDex | Public REST `/manga` endpoint | alternative titles, author/artist, description, tags, cover, year; all four content ratings are requested |
| AniList | Public GraphQL `Page.media(type: MANGA)` | native/romaji/English titles, staff, description, genres, cover, start date; searches `isAdult=false` and `isAdult=true` separately |

No DLsite Play login, purchased-work API, chapter/image downloader, E-Hentai account, Doujinshi.info account, MangaDex account, or AniList account is used. E-Hentai `gdata` lookups use gallery IDs and tokens returned by public gallery URLs; title search itself reads the public search page.

## Matching and merge policy

- A numeric Hitomi Gallery ID or Hitomi gallery/reader URL activates Hitomi-first enrichment.
- Direct E-Hentai gallery URLs, DLsite product codes, Doujinshi.info book URLs, MangaDex title URLs/UUIDs, and AniList manga URLs are resolved as direct IDs.
- Other title queries are searched against enabled catalogue providers in parallel.
- Supplementary results are merged only when normalized title/alias similarity clears the configured minimum (default `0.82`). Author overlap increases the score. Only the best candidate per supplementary source is merged.
- If Hitomi is the primary record, supplementary providers do not replace its title or source link.
- The search result includes `sources_used`, `source_links`, `source_match_scores`, and diagnostics for source lookup failures.
- All available metadata stays in the result object. `apply()` writes only into database columns that exist and are currently blank.
- Existing title, author, publisher, summary, date, genre, language, link, tags, and local cover are not overwritten.
- If `cover_image` is already set, no cover is downloaded. A missing cover is stored as WebP using BookOasis `cover_storage_service` path/name helpers.

## Install

Unzip this folder into:

```text
BookOasis_stable/plugins/metadata/hitomi_metadata/
```

The final layout must be:

```text
plugins/metadata/hitomi_metadata/
  __init__.py
  hitomi_metadata.py
  VERSION
  requirements.txt
  README.md
```

Restart the BookOasis container and enable **Hitomi.la 메타데이터 보완 통합** in Settings → Plugin Settings.

## Configuration

All supplementary sources are enabled by default. They can be disabled individually in the plug-in settings if a remote service is unavailable or not desired. `MIN_MATCH_SCORE` is conservative by default (0.82) to reduce accidental cross-title merges. AniList search runs separate general/adult queries (`isAdult=false` and `isAdult=true`). MangaDex search explicitly requests all four content ratings, including `pornographic`, so adult entries are not silently omitted.

## Important limitations

- E-Hentai's documented `gdata` API requires a gallery ID plus token, so it is used after public search results provide those values or from a directly supplied E-Hentai gallery URL. The plug-in does not bypass ExHentai authentication.
- DLsite metadata uses public catalogue/product information only; DLsite Play account functions are not used.
- Doujinshi.info public GET search/detail routes are used; authenticated user-library routes are not used.
- MangaDex and AniList are manga catalogues, not comprehensive doujinshi databases. Their matches are accepted only above the title/alias threshold. MangaDex requires attribution and its current API usage policy; this plug-in uses metadata/cover endpoints only, not chapter-reading endpoints.
- Public websites can change markup, endpoints, and request rules. A source failing does not block the others; errors are attached to `supplemental_errors` for diagnosis.
- The plug-in retrieves metadata and cover artwork only. It does not download full gallery/chapter images.
- Metadata and cover images remain subject to each source's terms and the original rights holders' copyright.

## BookOasis contract

- Inherits `plugins.metadata.base.BaseMetadataProvider`.
- Implements `search(db_type, query) -> list[dict]` and `apply(db_type, book_id, item_data) -> (bool, str)`.
- Uses `get_plugin_config`, `cache_get`, `cache_set`, `get_db_gateway`, and optional `dispatch_webhook`/`report_problem` helpers.
- Does not open a separate BookOasis HTTP session or ask for administrator credentials.
- No automatic `/api/webhook/scan` call is made. That endpoint is a scan trigger, not a metadata update endpoint.
