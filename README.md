# YM Hitomi Metadata Plugin for BookOasis

BookOasis `BaseMetadataProvider` 계약과 `kyobobook.py`의 DB Gateway/표지 저장 패턴을 따르는 Hitomi.la 개별 갤러리 메타데이터 플러그인입니다.

## 주요 기능

- Hitomi Gallery ID 또는 URL로 작품 조회
- 제목, 일본어 원제, 작가, 서클, 원작, 등장인물, 태그, 언어, 페이지 수 수집
- 갤러리 HTML에 실제로 공개된 페이지 썸네일 URL 수집
- 페이지별 파일명, 해시, 해상도, WebP/AVIF 제공 여부 및 썸네일 정보 반환
- BookOasis 플러그인 Redis 캐시 사용
- `BaseMetadataProvider.get_db_gateway(db_type)`로 `books` 테이블에 직접 적용
- `services.cover_storage_service`의 표지 경로/파일명 규칙을 사용해 표지를 WebP로 저장
- 선택적으로 BookOasis 표준 플러그인 웹훅 이벤트 발행

## BookOasis API / 인증 정보

**BookOasis API 주소, 관리자 계정, 관리자 비밀번호는 필요하지 않습니다.**

이 플러그인은 BookOasis 안에서 로드되는 메타데이터 플러그인이므로 `get_db_gateway(db_type)`를 통해 코어의 `PluginDatabaseGateway`에 접근합니다. 별도의 HTTP 호출로 BookOasis에 로그인하거나 API endpoint를 호출하지 않습니다.

`api_endpoints.md` §6의 `/api/webhook/scan`은 외부에서 라이브러리 재스캔을 요청하는 webhook입니다. 메타데이터 DB 저장 API가 아니며, 이번 플러그인의 `apply()`에서는 자동 호출하지 않습니다. 방금 업데이트한 정보를 스캐너가 다시 덮어쓰는 상황을 피하기 위해서입니다.

선택 설정인 `DISPATCH_WEBHOOK_EVENT`는 `BaseMetadataProvider.dispatch_webhook()`을 통해 `plugin.ym.hitomi_metadata.metadata_applied` 표준 이벤트를 발행합니다. 이 기능은 BookOasis 코어의 웹훅 디스패처를 사용하며, API URL/관리자 로그인 정보를 요구하지 않습니다. 외부 수신처는 BookOasis의 표준 이벤트 웹훅 환경변수 설정으로 관리합니다.

## 설치

압축을 푼 뒤 다음 경로에 파일을 복사합니다.

```bash
plugins/metadata/ym_hitomi_metadata/
```

예시:

```bash
cd /root/docker/BookOasis_stable
mkdir -p plugins/metadata/ym_hitomi_metadata
unzip -o ym_hitomi_metadata_plugin.zip -d /tmp/ym_hitomi_install
cp -a /tmp/ym_hitomi_install/ym_hitomi_metadata_plugin/. \
  plugins/metadata/ym_hitomi_metadata/
```

BookOasis 컨테이너를 재시작한 뒤 환경설정 > 플러그인 설정에서 **Hitomi.la 메타데이터**를 활성화합니다.

## 플러그인 설정

| 설정 | 기본값 | 설명 |
|---|---:|---|
| 요청 타임아웃 | `20`초 | Hitomi 요청 시간 제한 |
| 캐시 TTL | `3600`초 | Hitomi 메타데이터 캐시 유지 시간 |
| 페이지별 이미지 정보 포함 | 켜짐 | 이미지 파일별 정보와 썸네일 URL 반환 |
| 표지 이미지 저장 | 켜짐 | 첫 번째 갤러리 썸네일을 BookOasis 표지 폴더에 WebP로 저장 |
| Hitomi 태그를 장르에 적용 | 켜짐 | `books.genre` 컬럼이 있을 때 태그를 반영 |
| 적용 완료 표준 웹훅 이벤트 발행 | 꺼짐 | `plugin.ym.hitomi_metadata.metadata_applied` 이벤트 발행 |

## 검색 입력 예시

```text
123456
https://hitomi.la/galleries/123456.html
https://hitomi.la/reader/123456.html
```

검색 입력은 Gallery ID 또는 개별 갤러리 URL입니다. 임의의 제목 키워드 검색은 제공하지 않습니다.

## DB 적용 및 표지 저장

- 적용 대상은 선택한 `book_id`의 `books` 행 한 건입니다. 시리즈 전체를 수정하지 않습니다.
- `title`, `author`, `publisher`, `summary`(없으면 `description`), `link`, `genre`, `cover_image` 중 실제 테이블에 존재하는 컬럼만 갱신합니다.
- 표지 파일명은 코어의 `cover_filename_for(file_path, prefix="book")` 규칙을 따르고, DB에는 `cover_db_path(library_id, filename)` 형식의 상대 경로를 기록합니다.
- 커버 저장 서비스 import가 불가능한 구버전에서는 코어의 동일한 MD5 파일명 규칙을 이용한 경로로 폴백합니다.
- Pillow가 설치되어야 원격 썸네일을 WebP로 변환해 저장할 수 있습니다. 설치 목록은 `requirements.txt`에 포함되어 있습니다.
- 페이지별 이미지 정보는 검색 결과의 추가 필드 `images`로 반환됩니다. Hitomi 갤러리 HTML에 썸네일 URL이 나오지 않는 페이지는 빈 문자열일 수 있습니다.
- 원본 페이지 이미지 전체를 내려받거나 보관하지 않습니다.

## 개발 정보

- Plugin ID: `ym.hitomi_metadata`
- Version: `3.0.0`
- Entry class: `HitomiMetadataProvider`
- Dependencies: `requests`, `Pillow`
- Apply: BookOasis DB Gateway direct update (no BookOasis API credentials)

## 라이선스 및 이용 조건

BookOasis 코어 및 플러그인 배포 정책과 Hitomi.la의 이용 조건, 원작자의 저작권을 준수하십시오.
