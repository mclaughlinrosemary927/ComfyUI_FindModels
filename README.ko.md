<div align="center">

<img src="assets/logo.svg" width="104" height="104" alt="ComfyUI FindModels 로고">

<h1>ComfyUI_FindModels</h1>

<p><b>ComfyUI 워크플로에서 빠진 모델과 노드를 찾아, 이미 있는 것은 교체하고 없는 것은 Civitai·Hugging Face·Quark 공유에서 받아옵니다.</b><br>
설정 파일을 직접 고칠 필요도, 여러 탭에서 파일 이름을 대조할 필요도 없습니다.</p>

<p>
  <img alt="version" src="https://img.shields.io/badge/version-1.26.9-1f8fd6?style=flat-square">
  <img alt="ComfyUI custom node" src="https://img.shields.io/badge/ComfyUI-custom--node-5ad2ff?style=flat-square">
  <img alt="Python" src="https://img.shields.io/badge/python-%E2%89%A53.10-3b82f6?style=flat-square">
  <img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-16a34a?style=flat-square">
</p>

<p><a href="README.md">简体中文</a> | <a href="README.en.md">English</a> | <a href="README.ja.md">日本語</a> | <b>한국어</b></p>

<p><a href="#기능">기능</a> · <a href="#설치">설치</a> · <a href="#사용법">사용법</a> · <a href="#quark-넷디스크">Quark 넷디스크</a> · <a href="#매칭-규칙">매칭 규칙</a> · <a href="#개발">개발</a></p>

</div>

## 기능

### 스캔과 매칭

- 워크플로를 연 뒤 캔버스의 명시적 모델 선택 위젯을 자동으로 스캔합니다.
- 실행 중인 위젯 값, 커스텀 노드 내부의 중첩 위젯 값, 동적 로더가 사용하는 직렬화된 위젯 값도 스캔합니다.
- ComfyUI의 "워크플로 개요"와 같은 방식으로 내장 모델 메타데이터를 읽고, 잘못된 공식 모델 선택 값은
  "누락"으로 처리합니다.
- 모델 파일 선택 목록을 기준으로 모델 선택 위젯을 판별하며, 타입이 `combo`가 아닌 커스텀 다중 LoRA
  위젯도 포함합니다.
- 바이패스/비활성 노드는 무시하고, 실행 중인 combo 및 asset 위젯을 우선하며, 공식 모델 URL을 보존하고,
  같은 모델을 참조하는 노드를 하나로 묶습니다.
- checkpoint, LoRA, VAE, ControlNet, 텍스트 인코더, 확산 모델, embedding, 업스케일 모델을 인식합니다.
- `extra_model_paths.yaml`을 포함해 ComfyUI에 설정된 모델 경로를 사용합니다.
- "설치됨 / 적용 가능 / 누락"을 구분하고, 신뢰도가 높은 로컬 대체만 한 번의 클릭으로 적용합니다.
- 중국어 이름 등 커스텀 모델 선택 값은 디스크에 등록된 실제 파일과 대조합니다. 오래된 드롭다운 값이
  남아 있다는 이유만으로 "설치됨"으로 오판하지 않습니다.
- 직렬화된 워크플로 메타데이터, URL, 자유 입력 필드, 로더가 아닌 노드의 일반 `model` 필드는 무시해
  잘못된 누락 보고를 막습니다.

### 소스와 다운로드

- 후보 직접 링크만 제시하며, 검증되지 않은 파일을 자동으로 내려받지 않습니다.
- 후보 파일 크기를 표시하고, 다운로드가 끝나면 해당 노드에 파일을 다시 불러옵니다.
- 다운로드 중 수신 바이트, 전체 크기, 진행률을 실시간으로 표시합니다.
- 일시정지, HTTP Range 이어받기, 재시도, 취소를 지원합니다. 패널을 닫거나 페이지를 새로고침해도
  다운로드는 계속되며, 다시 열면 진행 상황이 복원됩니다.
- 기존 모델 파일을 덮어쓰지 않으며, 알 수 없는 모델 분류는 거부해 파일이 잘못된 폴더에 저장되는 것을 막습니다.
- 선택한 Civitai·Hugging Face·Quark 공유 후보를 해당 모델 폴더로 내려받습니다.
- 사용자가 지정한 외부 모델 라이브러리에서 "파일명 완전 일치"로 검색하고, 확인 후 운영체제 기본 폴더
  선택기로 라이브러리를 지정해 등록된 모델 폴더로 이동할 수 있습니다.

### Quark 넷디스크 연동

- 설정된 Quark 공유 라이브러리에서 누락된 파일명을 직접 검색하고, 로컬에 영구 인덱스를 만들어
  두 번째 검색부터는 밀리초 단위로 응답합니다.
- Quark 공유에서 온 다운로드는 먼저 내 드라이브로 전송한 뒤 공식 Quark PC 클라이언트에 작업을 넘깁니다.
  브라우저 직접 링크가 아니라 클라이언트 속도로 동작합니다.
- 방문자마다 선택적으로 Quark 로그인 Cookie를 저장할 수 있습니다. 저장 시 AES-256-GCM
  (사용할 수 없으면 HMAC-SHA256-CTR로 대체)으로 암호화하고, 마스터 키는 Windows DPAPI로 보호합니다.
  API는 Cookie 원문을 반환하지 않으며 작업 목록도 방문자별로 분리됩니다.
- 안내형 Cookie 패널: 클릭 한 번으로 `pan.quark.cn`을 열고, 복사해야 할 부분까지 스크롤해 강조 표시하며,
  DevTools 검색어를 한 번에 복사할 수 있습니다. 붙여넣은 내용을 분석하고 서버 검증 후 빨강/초록으로
  유효성을 표시합니다.
- 모델 라이브러리 링크는 설정 파일을 직접 편집하지 않고 패널에서 추가·삭제·초기화할 수 있습니다.

### 누락 노드

- ComfyUI 노드 레지스트리에 없는 노드 타입을 감지해 워크플로 패키지 정보와 ComfyUI-Manager 공식
  노드 맵으로 대조합니다.
- 누락 노드 카드는 모두 클릭할 수 있으며 재시도와 GitHub 검색을 제공합니다.
- 프런트엔드 전용 LiteGraph 확장이 등록한 노드 타입은 제외해 잘못된 보고를 막습니다.
- 검증된 매핑 또는 직접 입력한 GitHub 저장소에서 플러그인을 설치할 수 있습니다. 사용자가 선택한
  저장소만 설치하며, 중복 저장소 확인, 의존성 드라이런, 핵심 런타임 의존성 변경 차단, `pip check`를
  모두 수행합니다.

### 패널

- ComfyUI 상단 실행 바에 `查找模型`(모델 찾기) 버튼을 추가하고, 구형 실행 바용 대체 위치도 제공합니다.
- 누락 모델, 누락 노드, 다운로드, 설정을 독립 탭으로 나누고 캔버스에서 참조 노드를 찾을 수 있습니다.
- 시작 시에는 닫혀 있고, 열면 ComfyUI 기본 크기 조절 가능한 오른쪽 패널 안에 표시됩니다.

## 설치

`ComfyUI/custom_nodes`에 클론합니다:

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/mclaughlinrosemary927/ComfyUI_FindModels.git
```

ComfyUI를 재시작하면 상단 실행 바(실행 중 작업 제어 뒤, 속성 패널 토글 앞)에 상시 버튼이 나타납니다.
브라우저에 이미 ComfyUI가 열려 있었다면 `Ctrl+F5`를 한 번 눌러 프런트엔드 확장을 다시 불러오세요.

추가 Python 패키지는 필요하지 않습니다(`aiohttp`는 ComfyUI에 포함). `cryptography`를 설치하면
Quark Cookie 저장에 AES-256-GCM을 사용하고, 없으면 HMAC-SHA256-CTR로 대체하며 패널에 실제 방식을
표시합니다.

## 저장소 동기화 스크립트

여러 PC에서 개발할 때를 위해 `scripts/`에 세 가지 스크립트가 있습니다:

```powershell
.\scripts\setup-dev.bat   # Git / Python / 선택적 Node 확인 후 테스트와 구문 검사 실행
.\scripts\pull.bat        # 커밋되지 않은 변경이 있으면 가져오기를 거부
.\scripts\push.bat        # 테스트 → 스테이지 → 커밋 → 푸시
```

커밋 메시지는 `powershell -ExecutionPolicy Bypass -File .\scripts\push.ps1 "설명"`으로 지정할 수 있습니다.

`models/`, `external_model_folder.json`, `quark_auth/`, `quark_auth.json`, `quark_libraries.json`,
`quark_library_index.json`, `__pycache__/` 같은 실행 상태는 의도적으로 무시됩니다.
다른 PC에서 이어서 개발할 때는 먼저 `AGENTS.md`, 다음으로 `PROJECT_CONTEXT.md`를 읽으세요.

## 사용법

1. 워크플로를 ComfyUI에서 열거나 끌어다 놓습니다.
2. 자동으로 스캔되며, 상단 바 버튼으로 수동 실행할 수도 있습니다.
3. 로컬 대체 제안을 확인합니다.
4. `一键加载模型`을 누르면 신뢰도 높은 로컬 일치 항목을 노드에 기록하고, 개별 적용도 가능합니다.
5. 누락 모델에서는 `查找下载来源`을 눌러 Civitai·Hugging Face·Quark 후보를 선택합니다.
   파일은 해당 모델 폴더에 저장됩니다.
6. 누락 노드는 매핑된 저장소를 확인한 뒤 설치하거나, 직접 GitHub 저장소 URL을 입력하고 설치 후
   ComfyUI를 재시작합니다.

다운로드 결과는 후보일 뿐입니다. 내려받기 전에 모델 페이지, 라이선스, 베이스 모델, 파일명을 확인하세요.
일부 Civitai 파일은 로그인이 필요해 직접 링크가 로그인 페이지로 이동할 수 있습니다. 파일명이 워크플로의
누락 파일명과 정확히 일치하는 소스만 표시하며, 일치한 Quark 파일은 검색 링크 대신 다운로드 버튼으로
표시합니다.

## Quark 넷디스크

설정 탭의 "夸克网盘" 카드는 두 단계입니다:

1. **로그인 Cookie** — 진입 버튼을 눌러 열린 페이지에서 로그인하고, 안내에 따라 Cookie를 복사해
   붙여넣은 뒤 저장하고 검증합니다. 서버가 로그인 유효성을 확인했을 때만 카드가 초록색이 됩니다.
   Cookie는 저장 전에 암호화되고 방문자별로 분리되며, API로 원문이 반환되지 않습니다.
2. **모델 라이브러리** — 누락 파일명 검색 대상인 Quark 공유 링크를 조회·추가·삭제·초기화하고
   언제든 도달성을 다시 확인할 수 있습니다. 목록을 변경하면 인덱스가 무효화되고 다음 조회에서
   다시 만들어집니다(약 40초).

다운로드는 두 방식입니다. Civitai/Hugging Face는 HTTP 직접 링크를 쓰고, Quark 공유는 내 드라이브로
전송한 뒤 Quark PC 클라이언트에 작업을 주입합니다. 클라이언트가 실행 중이 아니면 필요한 디버그 포트와
함께 자동 실행합니다. 이미 실행 중인데 포트가 없으면 트레이 아이콘에서 종료 후 재시작해야 하며,
패널은 프로세스를 강제 종료하지 않고 그 사실을 안내합니다.

## 매칭 규칙

- 설정된 경로에 같은 이름 파일이 있음: 설치됨.
- 다른 설정된 하위 폴더에 같은 이름 파일이 있음: 적용 가능(노드 값을 해당 상대 경로로 바꿔야 함).
- 일반적인 정밀도/버전 접미사를 제거한 뒤 같은 이름: 설치됨.
- 비슷한 파일명: 신뢰도에 따라 "적용 가능" 또는 "누락"으로 표시.
- 자동 적용은 신뢰도 `0.86` 이상의 로컬 일치로 제한됩니다.

## 개인정보

워크플로의 모델 파일명이 Civitai, Hugging Face, 설정된 공개 Quark 공유로 전송되는 것은 다운로드 소스를
명시적으로 요청했을 때뿐입니다. 일반 스캔은 전부 로컬에서 수행됩니다. 플러그인 후보를 찾을 때는 누락
노드 이름이 ComfyUI-Manager 공식 노드 맵으로 전송됩니다. 선택적 Quark Cookie는 이 PC에 암호화되어
저장되고 버전 관리 대상이 아닌 경로에 놓이며, 로그와 API 응답에 출력되지 않습니다.

## 개발

저장소 루트에서 테스트를 실행합니다:

```bash
python -m unittest discover -s tests -v
```

Windows 포터블 빌드에서는 내장 인터프리터를 사용합니다:

```powershell
python_embeded\python.exe -B -c "import sys, unittest; sys.path.insert(0, '.'); unittest.TextTestRunner().run(unittest.defaultTestLoader.discover('tests'))"
```

프런트엔드 구문 검사:

```bash
node --check web/find_models.js
```

커밋 전 전체 점검 목록은 `AGENTS.md`를 참고하세요.

## 라이선스

MIT
