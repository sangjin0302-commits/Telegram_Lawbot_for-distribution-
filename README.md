# Telegram Law Bot

법제처 DRF(Open API)를 기반으로 법령, 판례, 해석례를 검색하고 Notion에 저장할 수 있는 텔레그램 법률 봇입니다.  
추가로 `/analyze` 명령을 통해 사실관계를 입력하면 핵심 쟁점, 잠정 적용 법령, 관련 판례/해석례 후보를 정리하는 1차 분석 기능도 제공합니다.

## 주요 기능

- `/law`: 법령 및 조문 조회
- `/compare`: 현재 시행본과 이전 시행본 비교
- `/prec`, `/precdetail`: 판례 검색 및 상세 조회
- `/interp`, `/interpretdetail`: 해석례 검색 및 상세 조회
- `/save`: 최근 조회 결과를 Notion DB에 저장
- `/analyze`: 사실관계를 입력하면 핵심 쟁점, 추가 확인 필요 사실, 잠정 적용 법령, 관련 판례/해석례 후보를 정리

## 프로젝트 구조

이 프로젝트는 다음 흐름으로 동작합니다.

- Telegram Bot → 사용자 명령 수신
- `app.py` → 법제처 DRF(Open API) 호출
- 결과 정리 → 텔레그램 메시지로 반환
- 필요 시 → Notion DB 저장

## 기술 스택

- Python
- python-telegram-bot
- requests
- BeautifulSoup4
- python-dotenv
- Notion API
- 국가법령정보센터 DRF(Open API)

## 지원 명령어

- `/start`
- `/law`
- `/compare`
- `/prec`
- `/precdetail`
- `/interp`
- `/interpretdetail`
- `/save`
- `/analyze`
- `/notiontest`

## 설치 방법

```bash
git clone https://github.com/sangjin0302-commits/Telegram_Lawbot_for-distribution-.git
cd telegram-law-bot-public
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

## 환경 변수 설정

프로젝트 루트에 `.env` 파일을 만들고 아래 값을 채워주세요.

```env
TELEGRAM_BOT_TOKEN=
NOTION_TOKEN=
NOTION_DATABASE_ID=
PRECEDENT_NOTION_DATABASE_ID=
INTERPRET_NOTION_DATABASE_ID=
LAW_OC=
DEBUG_NOTION=0
```

또는 `.env.example`를 복사해서 사용할 수 있습니다.

## 실행 방법

```bash
python app.py
```
