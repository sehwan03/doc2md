# doc2md

HWP · HWPX · PDF · DOCX · XLSX · PPTX 문서를 마크다운(.md)으로 일괄 변환하는 Tauri v2 데스크톱 앱.

## 이미지 처리 (PPTX · DOCX · PDF · HWP · HWPX)
AI가 읽기 좋은 마크다운을 목표로, 내용은 최대한 텍스트로 옮기고 텍스트가 아닌 것만 이미지로 가져옵니다. 이미지는 base64로 넣지 않고 `<문서이름>_images/` 폴더에 따로 저장한 뒤 상대 경로로 링크합니다.

| 형식 | 텍스트로 | 이미지로 |
| --- | --- | --- |
| PPTX | 본문 · 표 · 차트 데이터 · SmartArt 글자 | 그림 (EMF · WMF는 PNG로 변환) |
| DOCX | 본문 · 표 | 그림 |
| PDF | 본문 · 표 (페이지 표시 `<!-- Page number: N -->`) | 사진 · 스크린샷, 벡터 도표(차트 · 다이어그램 · 회로도) 영역, 스캔 페이지 |
| HWP | 본문 · 표 · 수식(스크립트) | 그림 |
| HWPX | 본문 · 표 · 수식(스크립트) · 차트 데이터 · 그림 캡션 | 그림 (묶음 개체 · 표 안 그림 포함) |

- PDF: 괘선이 있는 표는 마크다운 표로 옮기고(좁은 칸에서 줄바꿈된 글자는 다시 이어 붙임), 괘선 없는 표는 글자 정렬로 추정합니다. 모든 페이지에 반복되는 워터마크 · 머리글 로고 · 테두리는 그림에서 제외하고, 반복되는 머리글 · 바닥글 문장(쪽 번호 포함)은 본문에서 뺍니다. 도형 옆 제목 · 축 이름은 그림 영역에 포함합니다.
- PDF 본문: 줄마다 끊긴 문단은 다시 이어 붙이고, 정렬용 공백 · 목차 점선은 지웁니다. 도표 안 라벨은 그림에 이미 있으므로 텍스트에서 뺍니다(페이지 크기 도면은 부품 번호 확인용으로 텍스트 유지). 웹페이지 · UI 화면을 인쇄한 PDF처럼 글자 위주의 카드 레이아웃은 그림으로 만들지 않습니다.
- 글자를 외곽선(도형)으로 그린 PDF나 스캔 PDF는 글자를 텍스트로 뽑을 수 없어 이미지로 들어갑니다 (OCR 미지원).
- OLE 개체(HWP 차트 등)는 변환하지 못했다는 안내 문구만 남습니다.

```markdown
![슬라이드8 그림1 · 443×334 · ~197토큰](강의자료_images/s08_01.png)
```

- 링크에 슬라이드 번호 · 크기 · 예상 이미지 토큰(≈ 가로×세로÷750) · 대체 텍스트를 남겨, 이미지를 열지 않고도 필요 여부를 판단할 수 있습니다.
- 긴 변 1568px로 축소, 투명 · 단색 여백 자르기, 사진은 JPEG / 도식은 PNG
- 반복 이미지(로고 등)는 한 번만 저장하고 이후에는 `(반복 이미지: …)`로 표시, 64px 미만 아이콘과 빈 이미지는 생략
- EMF · WMF는 PNG로 변환, SmartArt 안의 글자는 텍스트 목록으로 추출
- 다시 변환하면 엔진이 만든 이미지 파일만 지우고 새로 저장합니다.
- 기본값은 **텍스트만** 저장합니다(엔진 옵션 `--no-images`). 상단의 **이미지 포함** 스위치를 켜면 위 규칙대로 이미지를 저장하고 링크합니다. 텍스트만 저장할 때는 PDF 도표 영역은 렌더링하지 않고, 도표 안 라벨은 텍스트로 남깁니다. 같은 위치에 이전에 만든 `_images` 폴더가 있으면 엔진이 만든 이미지를 지웁니다. 스캔 PDF처럼 글자가 없는 페이지는 내용이 비게 됩니다. 마지막 설정은 다음 실행 때도 유지됩니다.

## 구조
- `src/` — Vanilla HTML/CSS/JS 프론트엔드 (`withGlobalTauri`)
- `src-tauri/` — Rust 백엔드 (`collect_target_files`, `convert_batch`, `read_markdown`, `open_output_folder`)
- `python-engine/` — MarkItDown + 커스텀 HWP/HWPX 변환기, PyInstaller 사이드카

## 빌드
```bash
py -3 -m venv python-engine/venv
python-engine/venv/Scripts/python -m pip install "markitdown[all]" olefile pyinstaller
npm install
npm run build:engine     # -> src-tauri/binaries/converter-engine-<triple>.exe
npm run tauri build      # -> src-tauri/target/release/bundle/{nsis,msi}
```
