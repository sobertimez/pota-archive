"""버전 · 업데이트 확인 주소.

빌드할 때마다 VERSION을 올린다(예: 1.0.0 → 1.0.1 고침, 1.1.0 기능 추가).
UPDATE_URL: 소개·다운로드 페이지에 올린 version.json 주소. 비어 있으면 업데이트 확인을 하지 않는다.
version.json 꼴: {"version": "1.0.1", "url": "다운로드 페이지", "notes": "바뀐 점", "win": "윈도우 파일 주소", "mac": "맥 파일 주소"}
"""
VERSION = "1.0.4"
UPDATE_URL = "https://sobertimez.github.io/pota-archive/version.json"
