# -*- coding: utf-8 -*-
"""Hitomi.la + metadata fallback providers for BookOasis.

Search providers:
  * Hitomi.la galleryinfo (ID or URL)
  * E-Hentai public search + gdata API
  * DLsite public product metadata (no DLsite Play login)
  * Doujinshi.info public search/detail API
  * MangaDex public REST API
  * AniList public GraphQL API

The BookOasis apply() path uses BaseMetadataProvider's DB gateway and fills
only empty fields. Existing non-empty metadata and covers are never replaced.
"""

import hashlib
from concurrent.futures import ThreadPoolExecutor, as_completed
import html
import json
import os
import re
import tempfile
import time
import unicodedata
from difflib import SequenceMatcher
from html.parser import HTMLParser
from io import BytesIO
from urllib.parse import quote, urlencode, urlparse

import requests

from plugins.metadata.base import BaseMetadataProvider


class _AnchorParser(HTMLParser):
    """Collect anchor href/title/text from search-result HTML."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items = []
        self._current = None

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a":
            attrs = dict(attrs)
            self._current = {
                "href": attrs.get("href", ""),
                "title": attrs.get("title", ""),
                "text": [],
            }

    def handle_data(self, data):
        if self._current is not None and data:
            self._current["text"].append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "a" and self._current is not None:
            self._current["text"] = " ".join(self._current["text"]).strip()
            self.items.append(self._current)
            self._current = None


class HitomiMetadataProvider(BaseMetadataProvider):
    """Multi-source metadata provider for BookOasis."""

    id = "yume-script.hitomi_metadata"
    name = "Hitomi.la 메타데이터 보완 통합"
    is_searchable = True

    config_schema = [
        {"key": "TIMEOUT", "label": "외부 사이트 요청 타임아웃(초)", "type": "number", "default": 15},
        {"key": "CACHE_TTL", "label": "메타데이터 검색 캐시(초)", "type": "number", "default": 21600},
        {"key": "ENABLE_EHENTAI", "label": "E-Hentai 보완 사용", "type": "checkbox", "default": True},
        {"key": "ENABLE_DLSITE", "label": "DLsite 보완 사용", "type": "checkbox", "default": True},
        {"key": "ENABLE_DOUJINSHIINFO", "label": "Doujinshi.info 보완 사용", "type": "checkbox", "default": True},
        {"key": "ENABLE_MANGADEX", "label": "MangaDex 보완 사용", "type": "checkbox", "default": True},
        {"key": "ENABLE_ANILIST", "label": "AniList 보완 사용", "type": "checkbox", "default": True},
        {"key": "MAX_RESULTS_PER_SOURCE", "label": "사이트별 검색 후보 최대 개수", "type": "number", "default": 4},
        {"key": "MIN_MATCH_SCORE", "label": "자동 병합 최소 일치도(0.50~0.95)", "type": "number", "default": 0.82},
        {"key": "DOWNLOAD_COVER", "label": "빈 표지에 한해 로컬 표지 저장", "type": "checkbox", "default": True},
        {"key": "GET_TAGS_AS_GENRE", "label": "빈 장르에 태그 적용", "type": "checkbox", "default": True},
        {"key": "INCLUDE_IMAGE_LIST", "label": "Hitomi 페이지별 이미지 정보 포함", "type": "checkbox", "default": True},
        {"key": "DISPATCH_WEBHOOK_EVENT", "label": "적용 완료 이벤트 웹훅 발행", "type": "checkbox", "default": False},
    ]

    _UA = "Mozilla/5.0 (compatible; BookOasis-HitomiMetadata/4.0; +https://github.com/yume-script)"
    _TIMEOUT_DEFAULT = 15
    _MAX_COVER_BYTES = 20 * 1024 * 1024
    _APPLY_DB_TYPES = {"general", "adult"}
    _HITOMI_ID_PATTERNS = (
        re.compile(r"/(?:galleries|reader)/(\d+)(?:\.html)?", re.I),
        re.compile(r"/[^/]*?-(\d+)\.html(?:$|[?#])", re.I),
    )
    _DLSITE_CODE = re.compile(r"\b((?:RJ|BJ|VJ|RE|PC|AD)\d{5,})\b", re.I)
    _EHGALLERY = re.compile(r"https?://(?:www\.)?e-hentai\.org/g/(\d+)/([a-z0-9]+)/?", re.I)
    _MANGADEX_ID = re.compile(r"(?:mangadex\.org/title/)?([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.I)
    _ANILIST_ID = re.compile(r"anilist\.co/manga/(\d+)", re.I)
    _DOUJINSHI_SLUG = re.compile(r"^/book/([a-z0-9-]+)/?$", re.I)

    # Covers are downloaded only from known image hosts. This also prevents a
    # metadata response from being used as an arbitrary server-side URL fetch.
    _COVER_HOSTS = {
        "tn.hitomi.la", "ehgt.org", "e-hentai.org", "img.dlsite.jp",
        "img.dlsite.com", "contents.dlsite.com", "cdn.doujinshi.info",
        "uploads.mangadex.org", "s4.anilist.co", "anilist.co",
    }

    _ANI_QUERY = """query ($search: String!, $isAdult: Boolean!) {
      Page(page: 1, perPage: 6) {
        media(search: $search, type: MANGA, isAdult: $isAdult) {
          id
          title { romaji english native }
          description(asHtml: false)
          startDate { year month day }
          coverImage { extraLarge large }
          genres
          format
          siteUrl
          staff(perPage: 8) {
            edges { role node { name { full native } } }
          }
        }
      }
    }"""

    _ANI_ID_QUERY = """query ($id: Int) {
      Media(id: $id, type: MANGA) {
        id
        title { romaji english native }
        description(asHtml: false)
        startDate { year month day }
        coverImage { extraLarge large }
        genres
        format
        siteUrl
        staff(perPage: 8) {
          edges { role node { name { full native } } }
        }
      }
    }"""

    def _config(self, db_type):
        try:
            value = self.get_plugin_config(db_type, default={}) or {}
            return value if isinstance(value, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _bool(value, default=False):
        if value is None:
            return default
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on", "y"}
        return bool(value)

    @staticmethod
    def _int(value, default, low=0, high=86400):
        try:
            number = int(value)
        except (TypeError, ValueError):
            number = default
        return max(low, min(number, high))

    @staticmethod
    def _float(value, default, low=0.0, high=1.0):
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = default
        return max(low, min(number, high))

    def _session(self, timeout=None):
        session = requests.Session()
        session.headers.update({
            "User-Agent": self._UA,
            "Accept-Language": "ja,en-US;q=0.9,en;q=0.8,ko;q=0.7",
            "Accept": "application/json,text/html,application/xhtml+xml,*/*",
        })
        return session

    @staticmethod
    def _safe_json(response):
        try:
            return response.json()
        except Exception:
            return json.loads(response.text or "{}")

    @staticmethod
    def _empty(value):
        if value is None:
            return True
        if isinstance(value, str):
            return value.strip().casefold() in {"", "none", "null", "unknown", "n/a", "na", "-", "미상", "없음"}
        if isinstance(value, (list, tuple, dict, set)):
            return len(value) == 0
        return False

    @staticmethod
    def _names(values):
        result, seen = [], set()
        for value in values or []:
            if isinstance(value, dict):
                value = value.get("name") or value.get("value") or value.get("text")
            value = re.sub(r"\s+", " ", str(value or "")).strip()
            if value and value.casefold() not in seen:
                result.append(value)
                seen.add(value.casefold())
        return result

    @staticmethod
    def _clean_text(value):
        if not value:
            return ""
        value = html.unescape(str(value))
        value = re.sub(r"<\s*br\s*/?>", "\n", value, flags=re.I)
        value = re.sub(r"</\s*(?:p|div|li|h[1-6])\s*>", "\n", value, flags=re.I)
        value = re.sub(r"<[^>]+>", " ", value)
        value = re.sub(r"[ \t\f\v]+", " ", value)
        value = re.sub(r" *\n *", "\n", value)
        value = re.sub(r"\n{3,}", "\n\n", value)
        return value.strip()

    @staticmethod
    def _iso_date(value):
        if not value:
            return ""
        value = str(value).strip()
        m = re.search(r"(20\d{2}|19\d{2})[-/.年](\d{1,2})?[-/.月](\d{1,2})?", value)
        if m:
            year, month, day = m.group(1), m.group(2) or "01", m.group(3) or "01"
            try:
                return "%04d-%02d-%02d" % (int(year), int(month), int(day))
            except ValueError:
                return ""
        m = re.match(r"^(\d{4})$", value)
        return m.group(1) + "-01-01" if m else ""

    @staticmethod
    def _norm_title(value):
        value = unicodedata.normalize("NFKC", html.unescape(str(value or ""))).casefold()
        value = re.sub(r"\[[^\]]*\]|【[^】]*】|\([^)]*\)|（[^）]*）", " ", value)
        return "".join(ch for ch in value if ch.isalnum())

    @classmethod
    def _title_variants(cls, item):
        values = [item.get("title"), item.get("japanese_title"), item.get("title_jpn")]
        values.extend(item.get("aliases") or [])
        titles = []
        seen = set()
        for value in values:
            value = cls._norm_title(value)
            if value and value not in seen:
                titles.append(value)
                seen.add(value)
        return titles

    @classmethod
    def _similarity(cls, left, right):
        if not left or not right:
            return 0.0
        if left == right:
            return 1.0
        if left in right or right in left:
            shorter, longer = sorted((len(left), len(right)))
            if longer and shorter / float(longer) >= 0.55:
                return 0.92
        return SequenceMatcher(None, left, right).ratio()

    @classmethod
    def _match_score(cls, left, right):
        left_titles, right_titles = cls._title_variants(left), cls._title_variants(right)
        title_score = max((cls._similarity(a, b) for a in left_titles for b in right_titles), default=0.0)
        def author_tokens(item):
            raw = item.get("authors") or item.get("author") or []
            if isinstance(raw, str):
                values = re.split(r"[,;、/|]+", raw)
            else:
                values = cls._names(raw)
            return {cls._norm_title(value) for value in values if cls._norm_title(value)}

        left_authors = author_tokens(left)
        right_authors = author_tokens(right)
        author_match = bool(left_authors and right_authors and left_authors.intersection(right_authors))
        return min(1.0, title_score + (0.10 if author_match else 0.0))

    @staticmethod
    def _gallery_id(query):
        value = str(query or "").strip()
        if value.isdigit():
            return int(value)
        parsed = urlparse(value if "://" in value else "https://" + value)
        host = (parsed.hostname or "").lower()
        if host and not (host == "hitomi.la" or host.endswith(".hitomi.la")):
            return None
        for pattern in HitomiMetadataProvider._HITOMI_ID_PATTERNS:
            match = pattern.search(parsed.path or "")
            if match:
                return int(match.group(1))
        return None

    @staticmethod
    def _parse_gallery_js(text):
        match = re.search(r"(?:var|let|const)\s+galleryinfo\s*=\s*", text or "")
        if not match:
            raise ValueError("Hitomi galleryinfo를 찾지 못했습니다.")
        payload = (text[match.end():] or "").strip()
        data, _ = json.JSONDecoder().raw_decode(payload)
        if isinstance(data, list):
            return {"files": data}
        if not isinstance(data, dict):
            raise ValueError("Hitomi galleryinfo 데이터 형식이 올바르지 않습니다.")
        return data

    def _hitomi_thumbnail_urls(self, session, gallery_id, timeout):
        url = "https://hitomi.la/galleries/%s.html" % gallery_id
        try:
            response = session.get(url, timeout=timeout)
            if response.status_code == 404:
                return []
            response.raise_for_status()
            body = html.unescape(response.text or "")
            candidates = re.findall(
                r'''(?:https?:)?//tn\.hitomi\.la/(?:bigtn/)?[^"'\s<>]+?\.(?:jpg|jpeg|png|webp|avif)''',
                body, flags=re.I,
            )
            result = []
            for candidate in candidates:
                if candidate.startswith("//"):
                    candidate = "https:" + candidate
                parsed = urlparse(candidate)
                if parsed.scheme == "https" and parsed.hostname == "tn.hitomi.la" and candidate not in result:
                    result.append(candidate)
            return result
        except requests.RequestException:
            return []

    def _search_hitomi_gallery(self, session, gallery_id, timeout, cfg):
        js_url = "https://ltn.hitomi.la/galleries/%s.js" % gallery_id
        response = session.get(js_url, timeout=timeout)
        response.raise_for_status()
        raw = self._parse_gallery_js(response.text)
        files = raw.get("files") or []
        artists = self._names(raw.get("artists"))
        groups = self._names(raw.get("groups"))
        parodies = self._names(raw.get("parodys") or raw.get("parodies"))
        characters = self._names(raw.get("characters"))
        tags = self._names(raw.get("tags"))
        title = html.unescape(str(raw.get("title") or "")).strip()
        japanese_title = html.unescape(str(raw.get("japanese_title") or "")).strip()
        language = str(raw.get("language") or "").strip()
        thumbs = self._hitomi_thumbnail_urls(session, gallery_id, timeout)
        image_list = []
        if self._bool(cfg.get("INCLUDE_IMAGE_LIST"), True):
            for index, file_info in enumerate(files):
                if not isinstance(file_info, dict):
                    continue
                image_list.append({
                    "page": index + 1,
                    "filename": str(file_info.get("name") or ""),
                    "hash": str(file_info.get("hash") or ""),
                    "width": file_info.get("width"),
                    "height": file_info.get("height"),
                    "has_webp": bool(file_info.get("haswebp")),
                    "has_avif": bool(file_info.get("hasavif")),
                    "thumbnail": thumbs[index] if index < len(thumbs) else "",
                })
        description = []
        if japanese_title and japanese_title != title:
            description.append("일본어 원제: " + japanese_title)
        if language:
            description.append("언어: " + language)
        if groups:
            description.append("서클: " + ", ".join(groups))
        if parodies:
            description.append("원작: " + ", ".join(parodies))
        if characters:
            description.append("등장인물: " + ", ".join(characters))
        if tags:
            description.append("태그: " + ", ".join(tags))
        description.append("페이지 수: %s" % len(files))
        return {
            "title": title or "Hitomi Gallery %s" % gallery_id,
            "japanese_title": japanese_title,
            "aliases": [v for v in (title, japanese_title) if v],
            "author": ", ".join(artists),
            "authors": artists,
            "publisher": ", ".join(groups),
            "pubDate": "",
            "cover": thumbs[0] if thumbs else "",
            "description": "\n".join(description),
            "link": "https://hitomi.la/galleries/%s.html" % gallery_id,
            "gallery_id": gallery_id,
            "language": language,
            "artists": artists,
            "groups": groups,
            "parodies": parodies,
            "characters": characters,
            "tags": tags,
            "page_count": len(files),
            "images": image_list,
            "source": "Hitomi.la",
            "source_links": {"Hitomi.la": "https://hitomi.la/galleries/%s.html" % gallery_id},
            "_source": "hitomi",
        }

    # ------------------------------------------------------------------
    # E-Hentai: search HTML is public; gdata needs gallery id + token.
    # ------------------------------------------------------------------
    def _ehentai_gdata(self, session, gid, token, timeout):
        endpoint = "https://api.e-hentai.org/api.php"
        payload = {"method": "gdata", "gidlist": [[int(gid), str(token)]], "namespace": 1}
        response = session.post(endpoint, json=payload, timeout=timeout)
        response.raise_for_status()
        data = self._safe_json(response)
        rows = data.get("gmetadata") or []
        return rows[0] if rows else None

    def _ehentai_search(self, session, query, timeout, max_results):
        url = "https://e-hentai.org/"
        response = session.get(url, params={"f_search": query, "f_apply": "Apply Filter"}, timeout=timeout)
        response.raise_for_status()
        parser = _AnchorParser()
        parser.feed(response.text or "")
        gallery_links = []
        seen = set()
        for anchor in parser.items:
            href = html.unescape(anchor.get("href") or "")
            match = self._EHGALLERY.search(href)
            if not match:
                continue
            key = (match.group(1), match.group(2))
            if key not in seen:
                seen.add(key)
                gallery_links.append((key[0], key[1]))
            if len(gallery_links) >= max_results:
                break
        results = []
        for gid, token in gallery_links:
            try:
                row = self._ehentai_gdata(session, gid, token, timeout)
                if not row or row.get("expunged"):
                    continue
                tags = row.get("tags") or []
                artists, circles, other_tags = [], [], []
                for tag in tags:
                    tag = str(tag)
                    namespace, _, value = tag.partition(":")
                    if namespace == "artist":
                        artists.append(value)
                    elif namespace in {"group", "circle"}:
                        circles.append(value)
                    else:
                        other_tags.append(tag)
                posted = ""
                try:
                    posted = time.strftime("%Y-%m-%d", time.gmtime(int(row.get("posted") or 0)))
                except Exception:
                    pass
                results.append({
                    "title": row.get("title") or "",
                    "japanese_title": row.get("title_jpn") or "",
                    "aliases": [v for v in (row.get("title"), row.get("title_jpn")) if v],
                    "author": ", ".join(self._names(artists)),
                    "authors": self._names(artists),
                    "publisher": ", ".join(self._names(circles)),
                    "pubDate": posted,
                    "cover": row.get("thumb") or "",
                    "description": "분류: %s\n페이지 수: %s\n파일 크기: %s" % (
                        row.get("category") or "", row.get("filecount") or "", row.get("filesize") or ""),
                    "link": "https://e-hentai.org/g/%s/%s/" % (gid, token),
                    "tags": other_tags,
                    "page_count": row.get("filecount"),
                    "source": "E-Hentai",
                    "source_links": {"E-Hentai": "https://e-hentai.org/g/%s/%s/" % (gid, token)},
                    "_source": "ehentai",
                })
            except Exception:
                continue
        return results

    # ------------------------------------------------------------------
    # DLsite: public catalogue/product JSON endpoints; Play login unused.
    # ------------------------------------------------------------------
    def _dlsite_detail(self, session, product_id, site_id, timeout):
        product_id = product_id.upper()
        # First try the site's public product JSON endpoint.
        endpoints = [
            ("https://www.dlsite.com/%s/api/=/product.json" % site_id, {"workno": product_id}),
            ("https://www.dlsite.com/%s/product/info/ajax" % site_id, {"product_id": product_id}),
        ]
        raw = None
        for endpoint, params in endpoints:
            try:
                response = session.get(endpoint, params=params, timeout=timeout)
                if response.status_code >= 400:
                    continue
                data = self._safe_json(response)
                if isinstance(data, list) and data:
                    raw = data[0]
                elif isinstance(data, dict):
                    raw = data.get(product_id) or data
                if isinstance(raw, dict) and raw:
                    break
            except Exception:
                raw = None
        if not isinstance(raw, dict) or not raw:
            return None

        def list_value(*keys):
            for key in keys:
                value = raw.get(key)
                if isinstance(value, list):
                    return self._names(value)
                if value:
                    return [str(value)]
            return []

        title = raw.get("work_name") or raw.get("work_name_masked") or raw.get("name") or ""
        authors = list_value("author", "authors", "creater", "writer", "illustration", "scenario")
        circle = raw.get("circle") or raw.get("maker_name") or raw.get("brand") or ""
        publisher = raw.get("publisher") or raw.get("label_name") or raw.get("label") or circle
        genres = list_value("genre", "genres")
        cover = raw.get("work_image") or raw.get("image") or raw.get("work_image_url") or ""
        if cover.startswith("//"):
            cover = "https:" + cover
        link = "https://www.dlsite.com/%s/work/=/product_id/%s.html/" % (site_id, product_id)
        return {
            "title": str(title).strip(),
            "japanese_title": str(raw.get("work_name") or "").strip(),
            "aliases": [v for v in (title, raw.get("work_name_masked"), raw.get("title_name")) if v],
            "author": ", ".join(authors),
            "authors": authors,
            "publisher": str(publisher or "").strip(),
            "pubDate": self._iso_date(raw.get("regist_date") or raw.get("release_date") or raw.get("announce_date")),
            "cover": cover,
            "description": self._clean_text(raw.get("description") or raw.get("intro")),
            "link": link,
            "product_id": product_id,
            "circle": str(circle or "").strip(),
            "tags": genres,
            "page_count": raw.get("page_count") or raw.get("pages"),
            "source": "DLsite",
            "source_links": {"DLsite": link},
            "_source": "dlsite",
        }

    def _dlsite_search(self, session, query, timeout, max_results):
        direct = self._DLSITE_CODE.search(query or "")
        site_ids = ["maniax", "girls", "pro", "books", "home"]
        candidates = []
        if direct:
            product_id = direct.group(1).upper()
            for site_id in site_ids:
                item = self._dlsite_detail(session, product_id, site_id, timeout)
                if item and item.get("title"):
                    return [item]
            return []

        seen = set()
        # Search result pages are public catalogue pages. We fetch only a few
        # candidates; no downloads or account-only Play endpoints are touched.
        for site_id in site_ids:
            try:
                search_url = "https://www.dlsite.com/%s/fsr/=/keyword/%s/" % (
                    site_id, quote(query, safe=""))
                response = session.get(search_url, timeout=timeout)
                if response.status_code >= 400:
                    continue
                body = html.unescape(response.text or "")
                ids = re.findall(r"(?:product_id/|product_id=|/work/)([A-Z]{2}\d{5,})", body, flags=re.I)
                for product_id in ids:
                    product_id = product_id.upper()
                    if product_id in seen:
                        continue
                    seen.add(product_id)
                    candidates.append((product_id, site_id))
                    if len(candidates) >= max_results:
                        break
            except Exception:
                continue
            if len(candidates) >= max_results:
                break

        results = []
        for product_id, site_id in candidates[:max_results]:
            try:
                item = self._dlsite_detail(session, product_id, site_id, timeout)
                if item and item.get("title"):
                    results.append(item)
            except Exception:
                continue
        return results

    # ------------------------------------------------------------------
    # Doujinshi.info public GET endpoints. No token is sent or required for
    # the documented public search and detail routes.
    # ------------------------------------------------------------------
    def _doujinshi_normalize(self, detail, slug=None):
        if isinstance(detail, dict) and isinstance(detail.get("data"), dict):
            detail = detail["data"]
        if not isinstance(detail, dict):
            return None
        name = detail.get("name") or {}
        aliases = [name.get(k) for k in ("japanese", "romaji", "english") if name.get(k)]
        tags_block = detail.get("tags") or {}
        tag_rows = tags_block.get("data") or [] if isinstance(tags_block, dict) else []
        authors, circles, tags = [], [], []
        for tag in tag_rows:
            ttype = ((tag.get("type") or {}).get("slug") or "").lower()
            tname = tag.get("name") or {}
            display = tname.get("japanese") or tname.get("romaji") or tname.get("english")
            if not display:
                continue
            if ttype in {"artist", "author", "writer", "illustrator"}:
                authors.append(display)
            elif ttype == "circle":
                circles.append(display)
            else:
                tags.append(display)
        title = name.get("japanese") or name.get("english") or name.get("romaji") or ""
        slug = detail.get("slug") or slug or ""
        link = "https://doujinshi.info/book/%s" % slug if slug else "https://doujinshi.info/"
        return {
            "title": title,
            "japanese_title": name.get("japanese") or "",
            "aliases": aliases,
            "author": ", ".join(self._names(authors)),
            "authors": self._names(authors),
            "publisher": ", ".join(self._names(circles)),
            "pubDate": self._iso_date(detail.get("date_released")),
            "cover": detail.get("cover") or "",
            "description": "",
            "link": link,
            "tags": self._names(tags),
            "page_count": detail.get("pages"),
            "is_adult": detail.get("is_adult"),
            "source": "Doujinshi.info",
            "source_links": {"Doujinshi.info": link},
            "_source": "doujinshi_info",
        }

    def _doujinshi_search(self, session, query, timeout, max_results):
        query_value = str(query or "").strip()
        parsed = urlparse(query_value if "://" in query_value else "")
        host = (parsed.hostname or "").lower()
        direct_match = self._DOUJINSHI_SLUG.match(parsed.path or "") if host in {"doujinshi.info", "www.doujinshi.info"} else None
        if direct_match:
            slug = direct_match.group(1)
            response = session.get(
                "https://api.doujinshi.info/v1/book/%s" % quote(slug, safe=""), timeout=timeout)
            response.raise_for_status()
            item = self._doujinshi_normalize(self._safe_json(response), slug=slug)
            return [item] if item and item.get("title") else []

        response = session.get(
            "https://api.doujinshi.info/v1/search",
            params={"q": query_value, "limit": max_results}, timeout=timeout,
        )
        response.raise_for_status()
        data = self._safe_json(response)
        rows = data.get("data") or []
        results = []
        for row in rows[:max_results]:
            slug = row.get("slug") or ""
            detail = row
            if slug:
                try:
                    detail_response = session.get(
                        "https://api.doujinshi.info/v1/book/%s" % quote(slug, safe=""), timeout=timeout)
                    if detail_response.status_code == 200:
                        detail = self._safe_json(detail_response)
                except Exception:
                    detail = row
            item = self._doujinshi_normalize(detail, slug=slug)
            if item and item.get("title"):
                results.append(item)
        return results

    # ------------------------------------------------------------------
    # MangaDex public REST API.
    # ------------------------------------------------------------------
    def _mangadex_normalize(self, manga):
        if isinstance(manga, dict) and isinstance(manga.get("data"), dict):
            manga = manga["data"]
        if not isinstance(manga, dict):
            return None
        attrs = manga.get("attributes") or {}
        titles = attrs.get("title") or {}
        aliases = []
        for key in ("en", "ja-ro", "ja", "ko", "zh", "zh-hk"):
            if titles.get(key):
                aliases.append(titles[key])
        for alternate in attrs.get("altTitles") or []:
            if isinstance(alternate, dict):
                aliases.extend(alternate.values())
        title = titles.get("en") or titles.get("ja-ro") or titles.get("ja") or next(iter(titles.values()), "")
        authors, cover = [], ""
        for relationship in manga.get("relationships") or []:
            rtype = relationship.get("type")
            rattrs = relationship.get("attributes") or {}
            if rtype in {"author", "artist"} and rattrs.get("name"):
                authors.append(rattrs.get("name"))
            elif rtype == "cover_art" and rattrs.get("fileName"):
                cover = "https://uploads.mangadex.org/covers/%s/%s" % (
                    manga.get("id"), quote(rattrs.get("fileName"), safe=""))
        description_map = attrs.get("description") or {}
        description = description_map.get("en") or description_map.get("ja") or next(iter(description_map.values()), "")
        start = attrs.get("year")
        pub_date = "%s-01-01" % start if start else ""
        genres = []
        for tag in attrs.get("tags") or []:
            tag_name = (tag.get("attributes") or {}).get("name") or {}
            value = tag_name.get("en") or tag_name.get("ja") or ""
            if value:
                genres.append(value)
        link = "https://mangadex.org/title/%s" % manga.get("id")
        return {
            "title": title,
            "aliases": aliases,
            "author": ", ".join(self._names(authors)),
            "authors": self._names(authors),
            "publisher": "",
            "pubDate": pub_date,
            "cover": cover,
            "description": self._clean_text(description),
            "link": link,
            "tags": self._names(genres),
            "source": "MangaDex",
            "source_links": {"MangaDex": link},
            "_source": "mangadex",
        }

    def _mangadex_search(self, session, query, timeout, max_results):
        query_value = str(query or "").strip()
        direct = self._MANGADEX_ID.search(query_value)
        includes = [("includes[]", "author"), ("includes[]", "artist"), ("includes[]", "cover_art")]
        if direct:
            manga_id = direct.group(1)
            response = session.get(
                "https://api.mangadex.org/manga/%s" % manga_id, params=includes, timeout=timeout)
        else:
            # MangaDex defaults can omit the most restrictive rating. Request
            # all four ratings explicitly so general and adult catalog entries
            # are both searchable as requested.
            ratings = [("contentRating[]", value) for value in
                       ("safe", "suggestive", "erotica", "pornographic")]
            params = [("title", query_value), ("limit", str(max_results))] + ratings + includes
            response = session.get("https://api.mangadex.org/manga", params=params, timeout=timeout)
        response.raise_for_status()
        payload = self._safe_json(response)
        if direct:
            rows = [payload.get("data") or payload]
        else:
            rows = (payload.get("data") or [])[:max_results]
        results = []
        for manga in rows:
            item = self._mangadex_normalize(manga)
            if item and item.get("title"):
                results.append(item)
        return results

    # ------------------------------------------------------------------
    # AniList public GraphQL API.
    # ------------------------------------------------------------------
    def _anilist_normalize(self, media):
        if not isinstance(media, dict):
            return None
        title_data = media.get("title") or {}
        aliases = [title_data.get(k) for k in ("native", "romaji", "english") if title_data.get(k)]
        title = title_data.get("native") or title_data.get("romaji") or title_data.get("english") or ""
        authors = []
        for edge in (((media.get("staff") or {}).get("edges")) or []):
            role = str(edge.get("role") or "").lower()
            if "story" in role or "art" in role or "author" in role:
                node_name = ((edge.get("node") or {}).get("name") or {})
                if node_name.get("native") or node_name.get("full"):
                    authors.append(node_name.get("native") or node_name.get("full"))
        date_obj = media.get("startDate") or {}
        pub_date = ""
        if date_obj.get("year"):
            pub_date = "%04d-%02d-%02d" % (
                int(date_obj.get("year")), int(date_obj.get("month") or 1), int(date_obj.get("day") or 1))
        cover_obj = media.get("coverImage") or {}
        link = media.get("siteUrl") or ("https://anilist.co/manga/%s" % media.get("id"))
        return {
            "title": title,
            "aliases": aliases,
            "author": ", ".join(self._names(authors)),
            "authors": self._names(authors),
            "publisher": "",
            "pubDate": pub_date,
            "cover": cover_obj.get("extraLarge") or cover_obj.get("large") or "",
            "description": self._clean_text(media.get("description")),
            "link": link,
            "tags": self._names(media.get("genres") or []),
            "source": "AniList",
            "source_links": {"AniList": link},
            "_source": "anilist",
        }

    def _anilist_search(self, session, query, timeout, max_results):
        query_value = str(query or "").strip()
        direct = self._ANILIST_ID.search(query_value)
        if direct:
            response = session.post(
                "https://graphql.anilist.co",
                json={"query": self._ANI_ID_QUERY, "variables": {"id": int(direct.group(1))}},
                timeout=timeout,
            )
            response.raise_for_status()
            payload = self._safe_json(response)
            media = ((payload.get("data") or {}).get("Media"))
            rows = [media] if media else []
        else:
            # AniList's advanced browse example defaults isAdult to false.
            # Search both values so adult and general manga are both included.
            rows = []
            seen_ids = set()
            errors = []
            for adult_flag in (False, True):
                try:
                    response = session.post(
                        "https://graphql.anilist.co",
                        json={"query": self._ANI_QUERY,
                              "variables": {"search": query_value, "isAdult": adult_flag}},
                        timeout=timeout,
                    )
                    response.raise_for_status()
                    payload = self._safe_json(response)
                    current = (((payload.get("data") or {}).get("Page") or {}).get("media") or [])
                    for media in current[:max_results]:
                        media_id = media.get("id")
                        if media_id not in seen_ids:
                            seen_ids.add(media_id)
                            rows.append(media)
                except Exception as exc:
                    errors.append(str(exc)[:160])
            if not rows and errors:
                raise RuntimeError("AniList 일반/성인 검색 실패: " + "; ".join(errors))
        results = []
        for media in rows:
            item = self._anilist_normalize(media)
            if item and item.get("title"):
                results.append(item)
        return results

    # ------------------------------------------------------------------
    # Composite search / conservative matching.
    # ------------------------------------------------------------------
    def _cache_read(self, key):
        try:
            raw = self.cache_get(key)
            data = json.loads(raw) if raw else None
            return data if isinstance(data, list) else None
        except Exception:
            return None

    def _cache_write(self, key, value, ttl):
        if not ttl:
            return
        try:
            self.cache_set(key, json.dumps(value, ensure_ascii=False), ttl=ttl)
        except Exception:
            pass

    def _external_candidates(self, session, search_query, timeout, cfg):
        max_results = self._int(cfg.get("MAX_RESULTS_PER_SOURCE", 4), 4, 1, 8)
        jobs = [
            ("ENABLE_DOUJINSHIINFO", self._doujinshi_search),
            ("ENABLE_DLSITE", self._dlsite_search),
            ("ENABLE_EHENTAI", self._ehentai_search),
            ("ENABLE_MANGADEX", self._mangadex_search),
            ("ENABLE_ANILIST", self._anilist_search),
        ]
        active_jobs = [(key, fn) for key, fn in jobs if self._bool(cfg.get(key), True)]
        found = []
        errors = []

        def run_one(function):
            source_session = self._session(timeout)
            try:
                return function(source_session, search_query, timeout, max_results)
            finally:
                source_session.close()

        if not active_jobs:
            return found, errors
        with ThreadPoolExecutor(max_workers=min(5, len(active_jobs))) as executor:
            future_map = {executor.submit(run_one, function): key for key, function in active_jobs}
            for future in as_completed(future_map):
                config_key = future_map[future]
                try:
                    rows = future.result()
                    found.extend(row for row in (rows or []) if isinstance(row, dict) and row.get("title"))
                except Exception as exc:
                    errors.append("%s: %s" % (config_key.replace("ENABLE_", ""), str(exc)[:180]))
        return found, errors

    def _merge_records(self, records, match_score=None):
        # Source priority: Hitomi primary, then specialist doujin stores/databases,
        # then general manga catalogues.
        priority = {"hitomi": 0, "dlsite": 1, "doujinshi_info": 2, "ehentai": 3, "mangadex": 4, "anilist": 5}
        records = sorted(records, key=lambda row: priority.get(row.get("_source"), 99))
        merged = {
            "title": "", "japanese_title": "", "author": "", "authors": [],
            "publisher": "", "pubDate": "", "cover": "", "description": "",
            "link": "", "tags": [], "source": "", "source_links": {},
            "sources_used": [], "source_match_scores": {},
        }
        description_parts = []
        tags, authors, source_names = [], [], []
        for row in records:
            for field in ("title", "japanese_title", "author", "publisher", "pubDate", "cover", "description", "link"):
                if self._empty(merged.get(field)) and not self._empty(row.get(field)):
                    merged[field] = row.get(field)
            aliases = row.get("aliases") or []
            if not merged.get("japanese_title"):
                for alias in aliases:
                    if re.search(r"[\u3040-\u30ff\u3400-\u9fff]", str(alias)):
                        merged["japanese_title"] = alias
                        break
            authors.extend(row.get("authors") or [row.get("author")])
            tags.extend(row.get("tags") or [])
            desc = self._clean_text(row.get("description"))
            if desc and desc not in description_parts:
                description_parts.append(desc)
            source_name = row.get("source") or row.get("_source") or ""
            if source_name and source_name not in source_names:
                source_names.append(source_name)
            for k, v in (row.get("source_links") or {}).items():
                merged["source_links"].setdefault(k, v)
            key = row.get("source") or row.get("_source") or "unknown"
            merged["source_match_scores"][key] = round(float(row.get("_match_score", 0.0)), 3)
        merged["authors"] = self._names(authors)
        if not merged.get("author") and merged["authors"]:
            merged["author"] = ", ".join(merged["authors"])
        merged["tags"] = self._names(tags)
        if description_parts:
            merged["description"] = "\n\n".join(description_parts[:5])[:12000]
        merged["sources_used"] = source_names
        merged["source"] = " + ".join(source_names)
        merged["pubDate"] = self._iso_date(merged.get("pubDate"))
        merged["_match_score"] = match_score
        # Preserve the richest primary-provider data for display and optional extras.
        for row in records:
            for extra in ("gallery_id", "language", "artists", "groups", "parodies", "characters",
                          "page_count", "images", "product_id", "is_adult"):
                if extra not in merged and row.get(extra) not in (None, ""):
                    merged[extra] = row.get(extra)
        return merged

    def search(self, db_type, query):
        q = str(query or "").strip()
        if not q:
            return []
        cfg = self._config(db_type)
        timeout = self._int(cfg.get("TIMEOUT", self._TIMEOUT_DEFAULT), self._TIMEOUT_DEFAULT, 5, 60)
        ttl = self._int(cfg.get("CACHE_TTL", 21600), 21600, 0, 604800)
        cache_options = {
            "db_type": str(db_type or "general"),
            "sources": {key: self._bool(cfg.get(key), True) for key in (
                "ENABLE_EHENTAI", "ENABLE_DLSITE", "ENABLE_DOUJINSHIINFO", "ENABLE_MANGADEX", "ENABLE_ANILIST")},
            "max_results": self._int(cfg.get("MAX_RESULTS_PER_SOURCE", 4), 4, 1, 8),
            "min_score": self._float(cfg.get("MIN_MATCH_SCORE", 0.82), 0.82, 0.50, 0.95),
        }
        cache_material = json.dumps({"query": q, "options": cache_options}, ensure_ascii=False, sort_keys=True)
        cache_key = "composite:" + hashlib.sha256(cache_material.encode("utf-8")).hexdigest()
        cached = self._cache_read(cache_key) if ttl else None
        if cached is not None:
            return cached

        session = self._session(timeout)
        gallery_id = self._gallery_id(q)
        primary = None
        errors = []
        if gallery_id is not None:
            try:
                primary = self._search_hitomi_gallery(session, gallery_id, timeout, cfg)
            except Exception as exc:
                errors.append("Hitomi.la: %s" % str(exc)[:180])

        # Direct catalogue URLs/IDs are resolved before the general title search.
        direct_eh = self._EHGALLERY.search(q)
        if direct_eh:
            try:
                row = self._ehentai_gdata(session, direct_eh.group(1), direct_eh.group(2), timeout)
                if row and not row.get("expunged"):
                    tags = row.get("tags") or []
                    artists = [str(t).split(":", 1)[1] for t in tags if str(t).startswith("artist:")]
                    circles = [str(t).split(":", 1)[1] for t in tags if str(t).startswith(("group:", "circle:"))]
                    direct_row = {
                        "title": row.get("title") or "", "japanese_title": row.get("title_jpn") or "",
                        "aliases": [row.get("title"), row.get("title_jpn")], "author": ", ".join(artists),
                        "authors": artists, "publisher": ", ".join(circles), "cover": row.get("thumb") or "",
                        "tags": tags, "page_count": row.get("filecount"),
                        "link": q, "source": "E-Hentai", "source_links": {"E-Hentai": q}, "_source": "ehentai",
                    }
                    if not primary:
                        primary = direct_row
            except Exception as exc:
                errors.append("E-Hentai: %s" % str(exc)[:180])

        if primary is None:
            for config_key, function, pattern in (
                ("ENABLE_DOUJINSHIINFO", self._doujinshi_search, self._DOUJINSHI_SLUG),
                ("ENABLE_MANGADEX", self._mangadex_search, self._MANGADEX_ID),
                ("ENABLE_ANILIST", self._anilist_search, self._ANILIST_ID),
            ):
                if not self._bool(cfg.get(config_key), True):
                    continue
                parsed_direct = urlparse(q if "://" in q else "")
                if pattern is self._DOUJINSHI_SLUG:
                    matches_direct = (parsed_direct.hostname or "").lower() in {"doujinshi.info", "www.doujinshi.info"} and bool(pattern.match(parsed_direct.path or ""))
                else:
                    matches_direct = bool(pattern.search(q))
                if not matches_direct:
                    continue
                try:
                    direct_rows = function(session, q, timeout, 1)
                    primary = next((row for row in (direct_rows or []) if row.get("title")), None)
                    if primary:
                        break
                except Exception as exc:
                    errors.append("%s: %s" % (config_key.replace("ENABLE_", ""), str(exc)[:180]))

        search_query = ""
        if primary:
            search_query = primary.get("japanese_title") or primary.get("title") or q
        else:
            search_query = q
        search_query = re.sub(r"\s+", " ", str(search_query)).strip()[:180]

        candidates, source_errors = self._external_candidates(session, search_query, timeout, cfg)
        errors.extend(source_errors)
        min_score = self._float(cfg.get("MIN_MATCH_SCORE", 0.82), 0.82, 0.50, 0.95)

        # Treat an exact DLsite product-code lookup as a primary result instead
        # of comparing the code string with its human-readable title.
        direct_dlsite = self._DLSITE_CODE.search(q)
        if primary is None and direct_dlsite:
            wanted_code = direct_dlsite.group(1).upper()
            primary = next((row for row in candidates if str(row.get("product_id") or "").upper() == wanted_code), None)

        if primary:
            matched = [primary]
            # Keep only the strongest match from each supplementary provider.
            # This prevents several unrelated near-duplicate search hits from
            # the same catalogue being combined into one BookOasis record.
            best_by_source = {}
            for candidate in candidates:
                if candidate is primary or candidate.get("_source") == primary.get("_source"):
                    continue
                score = self._match_score(primary, candidate)
                if score >= min_score:
                    source_key = candidate.get("_source") or candidate.get("source") or "unknown"
                    if source_key not in best_by_source or score > best_by_source[source_key][0]:
                        best_by_source[source_key] = (score, candidate)
            for score, candidate in best_by_source.values():
                candidate["_match_score"] = score
                matched.append(candidate)
            primary["_match_score"] = 1.0
            result = self._merge_records(matched, match_score=1.0)
            # Keep primary ID/link and page list from Hitomi/E-Hentai intact.
            for key in ("gallery_id", "product_id", "page_count", "images", "language", "characters", "parodies"):
                if primary.get(key) not in (None, ""):
                    result[key] = primary[key]
            if primary.get("link"):
                result["link"] = primary["link"]
            result["supplemental_errors"] = errors
            results = [result]
        else:
            # Build conservative cross-source clusters. A candidate only merges
            # with another source when their title/alias match clears the threshold.
            query_probe = {"title": q, "aliases": [q]}
            ranked = []
            for candidate in candidates:
                score = self._match_score(query_probe, candidate)
                candidate["_query_score"] = score
                if score >= 0.40:
                    ranked.append(candidate)
            ranked.sort(key=lambda x: x.get("_query_score", 0), reverse=True)
            results = []
            used = set()
            for seed in ranked:
                if id(seed) in used:
                    continue
                cluster = [seed]
                used.add(id(seed))
                used_sources = {seed.get("_source")}
                for other in ranked:
                    if id(other) in used or other.get("_source") in used_sources:
                        continue
                    score = self._match_score(seed, other)
                    if score >= min_score:
                        other["_match_score"] = score
                        cluster.append(other)
                        used.add(id(other))
                        used_sources.add(other.get("_source"))
                merged = self._merge_records(cluster, match_score=seed.get("_query_score"))
                merged["supplemental_errors"] = errors
                results.append(merged)
                if len(results) >= 8:
                    break

        # Do not cache partial failures: retry the unavailable source on the
        # next search instead of keeping an incomplete result for hours.
        if ttl and not errors:
            self._cache_write(cache_key, results, ttl)
        return results

    # ------------------------------------------------------------------
    # BookOasis DB apply: only fill blank columns; never overwrite existing data.
    # ------------------------------------------------------------------
    @staticmethod
    def _row_dict(row):
        if row is None:
            return {}
        if isinstance(row, dict):
            return {str(k).lower(): v for k, v in row.items()}
        try:
            return {str(k).lower(): row[k] for k in row.keys()}
        except Exception:
            try:
                return {str(k).lower(): v for k, v in dict(row).items()}
            except Exception:
                return {}

    @staticmethod
    def _get_columns(gateway):
        columns = []
        try:
            rows = gateway.fetch_all("PRAGMA table_info(books)") or []
            for row in rows:
                data = HitomiMetadataProvider._row_dict(row)
                name = data.get("name")
                if name:
                    columns.append(str(name).lower())
        except Exception:
            pass
        if columns:
            return columns
        try:
            rows = gateway.fetch_all("SHOW COLUMNS FROM books") or []
            for row in rows:
                data = HitomiMetadataProvider._row_dict(row)
                name = data.get("field")
                if name:
                    columns.append(str(name).lower())
        except Exception:
            pass
        return columns

    def _download_cover(self, book, book_id, cover_url, cfg):
        parsed = urlparse(str(cover_url or ""))
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not any(host == h or host.endswith("." + h) for h in self._COVER_HOSTS):
            raise RuntimeError("표지 URL의 호스트가 허용 목록에 없습니다.")

        timeout = self._int(cfg.get("TIMEOUT", self._TIMEOUT_DEFAULT), self._TIMEOUT_DEFAULT, 5, 60)
        response = requests.get(
            cover_url, headers={"User-Agent": self._UA, "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"},
            stream=True, timeout=timeout,
        )
        response.raise_for_status()
        final = urlparse(response.url or cover_url)
        final_host = (final.hostname or "").lower()
        if final.scheme != "https" or not any(final_host == h or final_host.endswith("." + h) for h in self._COVER_HOSTS):
            raise RuntimeError("표지 다운로드가 허용되지 않은 호스트로 이동했습니다.")
        content_type = (response.headers.get("Content-Type") or "").split(";", 1)[0].lower()
        if content_type and not content_type.startswith("image/"):
            raise RuntimeError("표지 응답이 이미지 형식이 아닙니다.")
        data, size = [], 0
        for chunk in response.iter_content(chunk_size=65536):
            if not chunk:
                continue
            size += len(chunk)
            if size > self._MAX_COVER_BYTES:
                raise RuntimeError("표지 파일이 20MB 제한을 초과했습니다.")
            data.append(chunk)
        content = b"".join(data)
        if not content:
            raise RuntimeError("표지 이미지가 비어 있습니다.")

        try:
            from PIL import Image
        except ImportError as exc:
            raise RuntimeError("Pillow가 필요합니다. requirements.txt를 설치하세요.") from exc

        file_path = book.get("file_path") or str(book_id)
        library_id = book.get("library_id")
        try:
            from services.cover_storage_service import cover_db_path, cover_filename_for, get_covers_dir
            covers_root = get_covers_dir()
            filename = cover_filename_for(file_path, prefix="book")
            db_path = cover_db_path(library_id, filename)
        except ImportError:
            root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
            covers_root = os.path.join(root, "covers")
            filename = "book_%s.webp" % hashlib.md5(str(file_path).encode("utf-8")).hexdigest()
            db_path = "%s/%s" % (library_id, filename) if library_id is not None else filename

        target_dir = os.path.join(covers_root, str(library_id)) if library_id is not None else covers_root
        os.makedirs(target_dir, exist_ok=True)
        target_path = os.path.join(target_dir, filename)
        fd, temp_path = tempfile.mkstemp(suffix=".webp", dir=target_dir)
        os.close(fd)
        try:
            with Image.open(BytesIO(content)) as image:
                if image.mode not in ("RGB", "RGBA"):
                    image = image.convert("RGBA" if "transparency" in image.info else "RGB")
                image.save(temp_path, "WEBP", quality=94, method=6)
            os.chmod(temp_path, 0o644)
            os.replace(temp_path, target_path)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
        return db_path

    def apply(self, db_type, book_id, item_data):
        cfg = self._config(db_type)
        db_type = str(db_type or "general").strip().lower()
        if db_type not in self._APPLY_DB_TYPES:
            return False, "메타데이터 적용은 general/adult 서재에서만 지원합니다."
        if not isinstance(item_data, dict) or not item_data:
            return False, "적용할 메타데이터가 없습니다."

        try:
            gateway = self.get_db_gateway(db_type)
            book = self._row_dict(gateway.fetch_one("SELECT * FROM books WHERE id = ?", (book_id,)))
            if not book:
                return False, "도서 ID %s를 찾을 수 없습니다." % book_id
            columns = self._get_columns(gateway)
            if not columns:
                return False, "books 테이블 컬럼을 확인하지 못했습니다."

            updates = []
            params = []
            filled = []

            def fill_if_blank(column, value, label=None):
                column = str(column).lower()
                if column not in columns or self._empty(value):
                    return
                if not self._empty(book.get(column)):
                    return
                updates.append("%s = CASE WHEN %s IS NULL OR %s = '' THEN ? ELSE %s END" % (
                    column, column, column, column))
                params.append(value)
                filled.append(label or column)

            # Metadata fields are assigned only when the current DB value is blank.
            fill_if_blank("title", item_data.get("title"), "제목")
            fill_if_blank("author", item_data.get("author") or ", ".join(self._names(item_data.get("authors"))), "작가")
            fill_if_blank("publisher", item_data.get("publisher"), "출판사/서클")

            description = self._clean_text(item_data.get("description"))
            for desc_col in ("summary", "description", "synopsis"):
                if desc_col in columns and self._empty(book.get(desc_col)):
                    fill_if_blank(desc_col, description, "소개")
                    break

            fill_if_blank("link", item_data.get("link"), "외부 링크")
            fill_if_blank("isbn", item_data.get("isbn"), "ISBN")
            for date_col in ("release_date", "pub_date", "publication_date"):
                if date_col in columns and self._empty(book.get(date_col)):
                    fill_if_blank(date_col, self._iso_date(item_data.get("pubDate")), "발매일")
                    break

            if self._bool(cfg.get("GET_TAGS_AS_GENRE"), True):
                genres = self._names(item_data.get("tags") or item_data.get("genres") or [])
                if genres:
                    fill_if_blank("genre", ", ".join(genres), "장르/태그")
                    if "tags" in columns:
                        existing_tags = book.get("tags")
                        if self._empty(existing_tags):
                            fill_if_blank("tags", json.dumps(genres, ensure_ascii=False), "태그")

            fill_if_blank("language", item_data.get("language"), "언어")
            page_count = item_data.get("page_count") or item_data.get("pages")
            try:
                page_count_value = int(page_count) if page_count not in (None, "") else None
            except (TypeError, ValueError):
                page_count_value = None
            for page_col in ("page_count", "pages"):
                if page_col in columns and page_count_value:
                    fill_if_blank(page_col, page_count_value, "페이지 수")
                    break

            # Save cover only when cover_image is empty. Existing local cover is untouched.
            cover_warning = ""
            cover_saved = False
            if (self._bool(cfg.get("DOWNLOAD_COVER"), True)
                    and "cover_image" in columns and self._empty(book.get("cover_image"))
                    and item_data.get("cover")):
                try:
                    cover_path = self._download_cover(book, book_id, item_data.get("cover"), cfg)
                    if cover_path:
                        updates.append("cover_image = CASE WHEN cover_image IS NULL OR cover_image = '' THEN ? ELSE cover_image END")
                        params.append(cover_path)
                        filled.append("표지")
                        cover_saved = True
                        if "cover_updated_at" in columns:
                            updates.append("cover_updated_at = CURRENT_TIMESTAMP")
                except Exception as exc:
                    cover_warning = "표지 저장 생략: %s" % str(exc)[:240]

            # Persist source provenance only if the installation has such a column.
            if "metadata_source" in columns:
                fill_if_blank("metadata_source", item_data.get("source"), "메타데이터 출처")

            if not updates:
                return True, "기존 메타데이터가 모두 입력되어 있어 변경하지 않았습니다."

            gateway.execute("UPDATE books SET %s WHERE id = ?" % ", ".join(updates), params + [book_id])

            webhook_note = ""
            if self._bool(cfg.get("DISPATCH_WEBHOOK_EVENT"), False):
                try:
                    dispatcher = getattr(self, "dispatch_webhook", None)
                    if callable(dispatcher):
                        dispatcher("metadata_completed", {
                            "db_type": db_type,
                            "book_id": int(book_id),
                            "title": item_data.get("title"),
                            "sources": item_data.get("sources_used") or [item_data.get("source")],
                            "filled_fields": filled,
                            "cover_saved": cover_saved,
                        })
                        webhook_note = " 완료 이벤트를 발행했습니다."
                except Exception as exc:
                    webhook_note = " 웹훅 발행 실패: %s" % str(exc)[:160]

            message = "빈 메타데이터 %s개 항목을 보완했습니다: %s." % (len(filled), ", ".join(filled))
            if cover_warning:
                message += " " + cover_warning
            message += webhook_note
            return True, message

        except Exception as exc:
            try:
                reporter = getattr(self, "report_problem", None)
                if callable(reporter):
                    reporter(
                        "metadata_apply_failed",
                        title="외부 메타데이터 적용 실패",
                        detail=str(exc)[:500],
                        severity="action_required",
                        db_type=db_type,
                        target_type="book",
                        target_id=book_id,
                    )
            except Exception:
                pass
            return False, "메타데이터 적용 실패: %s" % str(exc)[:300]
