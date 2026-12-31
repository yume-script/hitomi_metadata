# -*- coding: utf-8 -*-
"""Hitomi.la metadata provider for BookOasis.

The provider searches one Hitomi gallery by gallery ID/URL. Applying a result
updates the selected books row through BookOasis' PluginDatabaseGateway and
stores the cover with BookOasis' local cover-storage rules.
"""

import hashlib
import html
import json
import os
import re
import tempfile
from io import BytesIO
from urllib.parse import urlparse

import requests

from plugins.metadata.base import BaseMetadataProvider


class HitomiMetadataProvider(BaseMetadataProvider):
    id = "yume-script.hitomi_metadata"
    name = "Hitomi.la 메타데이터"
    is_searchable = True

    config_schema = [
        {
            "key": "TIMEOUT",
            "label": "Hitomi 요청 타임아웃(초)",
            "type": "number",
            "default": 20,
        },
        {
            "key": "CACHE_TTL",
            "label": "메타데이터 캐시(초)",
            "type": "number",
            "default": 3600,
        },
        {
            "key": "INCLUDE_IMAGE_LIST",
            "label": "페이지별 이미지 정보 포함",
            "type": "checkbox",
            "default": True,
        },
        {
            "key": "DOWNLOAD_COVER",
            "label": "표지 이미지를 BookOasis 표지 폴더에 저장",
            "type": "checkbox",
            "default": True,
        },
        {
            "key": "GET_TAGS_AS_GENRE",
            "label": "Hitomi 태그를 장르에 적용",
            "type": "checkbox",
            "default": True,
        },
        {
            "key": "DISPATCH_WEBHOOK_EVENT",
            "label": "적용 완료 표준 웹훅 이벤트 발행",
            "type": "checkbox",
            "default": False,
        },
    ]

    _UA = "Mozilla/5.0 (compatible; YM-Hitomi-Metadata/3.0; +https://hitomi.la/)"
    _ID_PATTERNS = (
        re.compile(r"/(?:galleries|reader)/(\d+)(?:\.html)?", re.I),
        re.compile(r"/[^/]*?-(\d+)\.html(?:$|[?#])", re.I),
    )
    _ALLOWED_COVER_HOSTS = {"tn.hitomi.la", "hitomi.la"}
    _MAX_COVER_BYTES = 12 * 1024 * 1024
    _APPLY_DB_TYPES = {"general", "adult"}

    def _config(self, db_type):
        try:
            config = self.get_plugin_config(db_type, default={}) or {}
            return config if isinstance(config, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _as_bool(value, default=False):
        if value is None:
            return default
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    @staticmethod
    def _safe_int(value, default, minimum=0, maximum=86400):
        try:
            number = int(value)
        except (TypeError, ValueError):
            number = default
        return max(minimum, min(number, maximum))

    def _session(self, timeout=20):
        session = requests.Session()
        session.headers.update({
            "User-Agent": self._UA,
            "Referer": "https://hitomi.la/",
            "Accept": "application/json,text/javascript,text/html,*/*",
        })
        return session

    @classmethod
    def _gallery_id(cls, query):
        value = str(query or "").strip()
        if value.isdigit():
            return int(value)
        parsed = urlparse(value if "://" in value else "https://" + value)
        host = (parsed.hostname or "").lower()
        if host and not (host == "hitomi.la" or host.endswith(".hitomi.la")):
            raise ValueError("Hitomi.la 주소 또는 Gallery ID를 입력하세요.")
        for pattern in cls._ID_PATTERNS:
            match = pattern.search(parsed.path or "")
            if match:
                return int(match.group(1))
        raise ValueError(
            "Gallery ID를 URL에서 찾을 수 없습니다. 예: "
            "https://hitomi.la/galleries/123456.html"
        )

    @staticmethod
    def _parse_gallery_js(text):
        match = re.search(r"(?:var|let|const)\s+galleryinfo\s*=\s*", text)
        if not match:
            raise ValueError("Hitomi 응답에서 galleryinfo 데이터를 찾지 못했습니다.")
        payload = re.sub(r";\s*$", "", text[match.end():].strip())
        try:
            data, _ = json.JSONDecoder().raw_decode(payload)
        except json.JSONDecodeError as exc:
            raise ValueError("Hitomi galleryinfo JSON 파싱에 실패했습니다.") from exc
        if isinstance(data, list):
            return {"files": data}
        if not isinstance(data, dict):
            raise ValueError("지원하지 않는 galleryinfo 데이터 형식입니다.")
        return data

    @staticmethod
    def _tag_values(items):
        result = []
        for item in items or []:
            if isinstance(item, dict):
                value = item.get("name") or item.get("tag") or item.get("text") or item.get("display")
                namespace = item.get("type") or item.get("namespace")
                if value:
                    result.append({"name": str(value).strip(), "type": str(namespace or "")})
            elif item:
                result.append({"name": str(item).strip(), "type": ""})
        return [item for item in result if item["name"]]

    @staticmethod
    def _unique_names(*groups):
        names = []
        seen = set()
        for group in groups:
            for item in group or []:
                name = item.get("name") if isinstance(item, dict) else item
                name = str(name or "").strip()
                if name and name.casefold() not in seen:
                    names.append(name)
                    seen.add(name.casefold())
        return names

    def _thumbnail_urls(self, session, gallery_id, timeout):
        """Read thumbnail URLs published in the gallery HTML (do not synthesize them)."""
        urls = []
        page_url = f"https://hitomi.la/galleries/{gallery_id}.html"
        try:
            response = session.get(page_url, timeout=timeout)
            if response.status_code == 404:
                return urls
            response.raise_for_status()
            body = html.unescape(response.text or "")
            patterns = (
                r'''((?:https?:)?//tn\.hitomi\.la/(?:bigtn/)?[^\"'\s<>]+?\.(?:jpg|jpeg|png|webp|avif))''',
                r'''(/bigtn/[^\"'\s<>]+?\.(?:jpg|jpeg|png|webp|avif))''',
            )
            for pattern in patterns:
                for match in re.findall(pattern, body, re.I):
                    candidate = match.strip()
                    if candidate.startswith('//'):
                        candidate = 'https:' + candidate
                    elif candidate.startswith('/'):
                        candidate = 'https://tn.hitomi.la' + candidate
                    parsed = urlparse(candidate)
                    if parsed.scheme != 'https' or (parsed.hostname or '').lower() != 'tn.hitomi.la':
                        continue
                    if candidate not in urls:
                        urls.append(candidate)
                if urls:
                    break
        except requests.RequestException:
            # Metadata can still be returned when the thumbnail page is unavailable.
            pass
        return urls

    def _collect(self, db_type, query):
        gallery_id = self._gallery_id(query)
        cfg = self._config(db_type)
        ttl = self._safe_int(cfg.get("CACHE_TTL", 3600), 3600, 0, 86400)
        cache_key = f"gallery:{gallery_id}"

        if ttl:
            try:
                cached = self.cache_get(cache_key)
                if cached:
                    parsed = json.loads(cached)
                    if isinstance(parsed, dict):
                        return parsed
            except Exception:
                pass

        timeout = self._safe_int(cfg.get("TIMEOUT", 20), 20, 5, 60)
        session = self._session(timeout)
        js_url = f"https://ltn.hitomi.la/galleries/{gallery_id}.js"
        response = session.get(js_url, timeout=timeout)
        if response.status_code == 404:
            raise ValueError(f"Hitomi Gallery {gallery_id}를 찾을 수 없습니다.")
        response.raise_for_status()
        raw = self._parse_gallery_js(response.text)

        files = raw.get("files") or []
        artists = self._tag_values(raw.get("artists"))
        groups = self._tag_values(raw.get("groups"))
        parodies = self._tag_values(raw.get("parodys") or raw.get("parodies"))
        characters = self._tag_values(raw.get("characters"))
        tags = self._tag_values(raw.get("tags"))
        language = str(raw.get("language") or "").strip()
        title = html.unescape(str(raw.get("title") or "")).strip()
        japanese_title = html.unescape(str(raw.get("japanese_title") or "")).strip()

        thumbnail_urls = self._thumbnail_urls(session, gallery_id, timeout)
        include_images = self._as_bool(cfg.get("INCLUDE_IMAGE_LIST"), True)
        image_items = []
        if include_images:
            for index, file_info in enumerate(files):
                if not isinstance(file_info, dict):
                    continue
                image_items.append({
                    "page": index + 1,
                    "filename": str(file_info.get("name") or ""),
                    "hash": str(file_info.get("hash") or ""),
                    "width": file_info.get("width"),
                    "height": file_info.get("height"),
                    "has_webp": bool(file_info.get("haswebp")),
                    "has_avif": bool(file_info.get("hasavif")),
                    "thumbnail": thumbnail_urls[index] if index < len(thumbnail_urls) else "",
                })

        cover_url = thumbnail_urls[0] if thumbnail_urls else ""
        source_url = f"https://hitomi.la/galleries/{gallery_id}.html"
        description_parts = []
        if japanese_title and japanese_title != title:
            description_parts.append(f"일본어 원제: {japanese_title}")
        if language:
            description_parts.append(f"언어: {language}")
        if groups:
            description_parts.append("서클: " + ", ".join(self._unique_names(groups)))
        if parodies:
            description_parts.append("원작: " + ", ".join(self._unique_names(parodies)))
        if characters:
            description_parts.append("등장인물: " + ", ".join(self._unique_names(characters)))
        if tags:
            description_parts.append("태그: " + ", ".join(self._unique_names(tags)))
        description_parts.append(f"페이지 수: {len(files)}")

        item = {
            # Standard BookOasis metadata fields.
            "title": title or f"Hitomi Gallery {gallery_id}",
            "author": ", ".join(self._unique_names(artists)),
            "publisher": ", ".join(self._unique_names(groups)),
            "pubDate": "",
            "cover": cover_url,
            "description": "\n".join(description_parts),
            "link": source_url,
            # Additional provider-specific fields for integrations/inspection.
            "gallery_id": gallery_id,
            "japanese_title": japanese_title,
            "language": language,
            "artists": artists,
            "groups": groups,
            "parodies": parodies,
            "characters": characters,
            "tags": tags,
            "page_count": len(files),
            "images": image_items,
            "thumbnail_count": len(thumbnail_urls),
            "source": "Hitomi.la",
        }

        if ttl:
            try:
                self.cache_set(cache_key, json.dumps(item, ensure_ascii=False), ttl=ttl)
            except Exception:
                pass
        return item

    def search(self, db_type, query):
        """Return list[dict], matching the current BaseMetadataProvider contract."""
        if not str(query or "").strip():
            return []
        try:
            return [self._collect(db_type, query)]
        except Exception as exc:
            # The metadata provider contract expects a list, not a success/items envelope.
            print(f"[HitomiMetadataProvider] search failed: {exc}")
            try:
                if hasattr(self, "report_problem"):
                    self.report_problem(
                        "hitomi_search_failed",
                        title="Hitomi.la 메타데이터 조회 실패",
                        detail=str(exc)[:500],
                        severity="notice",
                        db_type=db_type,
                    )
            except Exception:
                pass
            return []

    @staticmethod
    def _row_dict(row):
        if row is None:
            return {}
        if isinstance(row, dict):
            return row
        try:
            return dict(row)
        except Exception:
            keys = getattr(row, "keys", None)
            if callable(keys):
                return {key: row[key] for key in keys()}
        return {}

    @staticmethod
    def _row_value(row, key, default=None):
        if not row:
            return default
        try:
            value = row[key]
            return default if value is None else value
        except Exception:
            return row.get(key, default) if isinstance(row, dict) else default

    @staticmethod
    def _get_book_columns(gateway):
        """Inspect columns on SQLite or MariaDB, following the Kyobo plugin pattern."""
        columns = []
        try:
            info = gateway.fetch_all("PRAGMA table_info(books)")
            for row in info or []:
                row = HitomiMetadataProvider._row_dict(row)
                name = row.get("name") or row.get("Name")
                if name:
                    columns.append(str(name).lower())
        except Exception:
            pass

        if columns:
            return columns

        try:
            info = gateway.fetch_all("SHOW COLUMNS FROM books")
            for row in info or []:
                row = HitomiMetadataProvider._row_dict(row)
                name = row.get("Field") or row.get("field")
                if name:
                    columns.append(str(name).lower())
        except Exception:
            pass
        return columns

    def _download_cover(self, book, book_id, cover_url, cfg):
        """Store a WebP cover using BookOasis' own cover path and filename rules."""
        if not cover_url:
            return None

        parsed = urlparse(str(cover_url))
        if parsed.scheme != "https" or (parsed.hostname or "").lower() not in self._ALLOWED_COVER_HOSTS:
            raise RuntimeError("허용되지 않은 표지 이미지 주소입니다.")

        timeout = self._safe_int(cfg.get("TIMEOUT", 20), 20, 5, 60)
        response = requests.get(
            cover_url,
            headers={"User-Agent": self._UA, "Referer": "https://hitomi.la/"},
            stream=True,
            timeout=timeout,
        )
        response.raise_for_status()
        final_url = urlparse(response.url or cover_url)
        if (final_url.hostname or "").lower() not in self._ALLOWED_COVER_HOSTS:
            raise RuntimeError("표지 다운로드가 허용되지 않은 호스트로 이동했습니다.")

        content_type = (response.headers.get("Content-Type") or "image/jpeg").split(";", 1)[0].strip().lower()
        if not content_type.startswith("image/"):
            raise RuntimeError(f"표지 응답이 이미지가 아닙니다: {content_type}")

        chunks = []
        total = 0
        for chunk in response.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            total += len(chunk)
            if total > self._MAX_COVER_BYTES:
                raise RuntimeError("표지 이미지가 12MB 제한을 초과했습니다.")
            chunks.append(chunk)
        content = b"".join(chunks)
        if not content:
            raise RuntimeError("표지 이미지가 비어 있습니다.")

        try:
            from PIL import Image
        except ImportError as exc:
            raise RuntimeError("표지 변환에 Pillow가 필요합니다. requirements.txt 의존성을 설치하세요.") from exc

        file_path = self._row_value(book, "file_path") or str(book_id)
        library_id = self._row_value(book, "library_id")

        try:
            from services.cover_storage_service import (
                cover_db_path,
                cover_filename_for,
                get_covers_dir,
            )
            covers_root = get_covers_dir()
            cover_filename = cover_filename_for(file_path, prefix="book")
            db_cover_path = cover_db_path(library_id, cover_filename)
        except ImportError:
            # Compatibility fallback for older BookOasis builds; keep the same naming rule.
            project_root = os.path.abspath(
                os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")
            )
            covers_root = os.path.join(project_root, "covers")
            digest = hashlib.md5(str(file_path).encode("utf-8")).hexdigest()
            cover_filename = f"book_{digest}.webp"
            db_cover_path = f"{library_id}/{cover_filename}" if library_id is not None else cover_filename

        cover_dir = os.path.join(covers_root, str(library_id)) if library_id is not None else covers_root
        os.makedirs(cover_dir, exist_ok=True)
        dest_path = os.path.join(cover_dir, cover_filename)
        fd, temp_path = tempfile.mkstemp(suffix=".webp", dir=cover_dir)
        os.close(fd)
        try:
            with Image.open(BytesIO(content)) as image:
                if image.mode not in ("RGB", "RGBA"):
                    image = image.convert("RGBA" if "transparency" in image.info else "RGB")
                image.save(temp_path, "WEBP", quality=95, method=6)
            os.chmod(temp_path, 0o644)
            os.replace(temp_path, dest_path)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)

        return db_cover_path

    def apply(self, db_type, book_id, item_data):
        """Apply metadata directly through BookOasis' PluginDatabaseGateway.

        This intentionally does not call BookOasis HTTP APIs and does not require
        an API URL, administrator username, password, or webhook token.
        """
        cfg = self._config(db_type)
        db_type = str(db_type or "general").strip().lower()
        if db_type not in self._APPLY_DB_TYPES:
            return False, "Hitomi 메타데이터는 general/adult DB에 적용할 수 있습니다."
        if not isinstance(item_data, dict) or not item_data:
            return False, "적용할 메타데이터가 없습니다."

        try:
            gateway = self.get_db_gateway(db_type)
            book = self._row_dict(
                gateway.fetch_one("SELECT * FROM books WHERE id = ?", (book_id,))
            )
            if not book:
                return False, f"도서 ID {book_id}를 찾을 수 없습니다."

            columns = self._get_book_columns(gateway)
            if not columns:
                return False, "books 테이블의 컬럼 정보를 확인하지 못했습니다. DB 엔진 또는 테이블 권한을 확인하세요."

            set_parts = []
            params = []

            def add_if_allowed(column, value):
                if column in columns and value not in (None, ""):
                    set_parts.append(f"{column} = ?")
                    params.append(value)

            add_if_allowed("title", str(item_data.get("title") or "").strip())
            add_if_allowed("author", str(item_data.get("author") or "").strip())
            add_if_allowed("publisher", str(item_data.get("publisher") or "").strip())

            description = str(item_data.get("description") or "").strip()
            if "summary" in columns:
                add_if_allowed("summary", description)
            elif "description" in columns:
                add_if_allowed("description", description)

            add_if_allowed("link", str(item_data.get("link") or "").strip())

            if self._as_bool(cfg.get("GET_TAGS_AS_GENRE"), True):
                tags = self._unique_names(item_data.get("tags", []))
                add_if_allowed("genre", ", ".join(tags))

            cover_warning = ""
            cover_db_path = None
            if self._as_bool(cfg.get("DOWNLOAD_COVER"), True) and item_data.get("cover") and "cover_image" in columns:
                try:
                    cover_db_path = self._download_cover(book, book_id, item_data.get("cover"), cfg)
                except Exception as exc:
                    cover_warning = f"표지 저장 생략: {exc}"
            if cover_db_path:
                add_if_allowed("cover_image", cover_db_path)
                if "cover_updated_at" in columns:
                    set_parts.append("cover_updated_at = CURRENT_TIMESTAMP")

            if not set_parts:
                return False, "적용 가능한 메타데이터 컬럼이 없습니다."

            sql = "UPDATE books SET %s WHERE id = ?" % ", ".join(set_parts)
            gateway.execute(sql, params + [book_id])

            webhook_note = ""
            if self._as_bool(cfg.get("DISPATCH_WEBHOOK_EVENT"), False):
                try:
                    dispatcher = getattr(self, "dispatch_webhook", None)
                    if callable(dispatcher):
                        dispatcher("metadata_applied", {
                            "db_type": db_type,
                            "book_id": int(book_id),
                            "gallery_id": item_data.get("gallery_id"),
                            "title": item_data.get("title"),
                            "source_url": item_data.get("link"),
                            "cover_saved": bool(cover_db_path),
                        })
                        webhook_note = " 표준 웹훅 이벤트를 발행했습니다."
                except Exception as exc:
                    webhook_note = f" 웹훅 이벤트 발행 실패: {exc}"

            message = "[Hitomi.la] 메타데이터를 도서 정보에 적용했습니다."
            if cover_db_path:
                message += " 표지도 BookOasis 표지 폴더에 저장했습니다."
            if cover_warning:
                message += " " + cover_warning
            message += webhook_note
            return True, message

        except Exception as exc:
            try:
                if hasattr(self, "report_problem"):
                    self.report_problem(
                        "hitomi_apply_failed",
                        title="Hitomi 메타데이터 적용 실패",
                        detail=str(exc)[:500],
                        severity="action_required",
                        db_type=db_type,
                        target_type="book",
                        target_id=book_id,
                    )
            except Exception:
                pass
            print(f"[HitomiMetadataProvider] apply failed for book_id={book_id!r}: {exc}")
            return False, f"메타데이터 적용 실패: {exc}"
