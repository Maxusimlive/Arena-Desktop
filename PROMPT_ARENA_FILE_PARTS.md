# Промпт для второго агента: форма file-части arena.ai Agent Mode

Скопируй всё, что ниже линии, в нового агента (у него должен быть прямой сетевой доступ к arena.ai и/или возможность читать frontend-JS сайта).

---

## Роль и цель

Ты — протокольный реверс-инженер. Найди ТОЧНУЮ wire-форму file-части (вложения) в запросе добавления сообщения Arena.ai Agent Mode (`POST .../api/chat/<chat>/...` append-эндпоинт native-сессий) и/или недостающий вызов регистрации аплоада, из-за отсутствия которого агент-рантайм Arena не видит прикреплённый файл. Верни спецификацию поле-за-полем и минимальный патч для двух функций нашего клиента. Не переписывай ничего вокруг.

## Контекст клиента

- Репозиторий: `Maxusimlive/Arena-Desktop`, ветка `arena/163c20ec-arena-desktop`.
- Клиент шлёт сообщения в Agent Mode не через браузер, а прямыми HTTPS-запросами: create session → append body (`payload.message.parts`) → subscribe на stream записи сессии.
- Файлы клиента: `arena/native_agent.py` (`user_message()` строит parts), `arena/web/app.py` (route `/api/uploads`, kind=agent: mint → PUT → результат в композер; `_native_agent_run()` строит append body), `arena/contracts.py` (PATHS).
- Форма append body (работает для текста): `{"payload": {"message": {"id": uuid, "role": "user", "parts": [...]}, "clientData": {...}, ...}}`; text-part `{"type":"text","text":...}` принимается всегда.

## Что уже проверено и НЕ работает (история гипотез, не повторяй их)

1. part `{"type":"file","url":"/api/chat/workspace/cas/user/<urlsafe-sha256>","mediaType","filename"}` → append HTTP 200, но ход умирает: stream отдаёт error-запись с пустым текстом + turn-complete, 0 контента (~2 записи). Без file-части тот же ход живёт.
2. То же + `size`, `hash` (6.12.3) — не помогло: mint не возвращает никаких metadata-полей.
3. Ключ минта имеет форму `cas/users/<account-uuid>/<urlsafe-sha256>`; part url = `/api/chat/workspace/` + key (6.12.5) — append 200, ход всё равно умер.
4. `GET https://arena.ai/api/chat/workspace/cas/users/<uuid>/<obj>` с ПОЛНОЙ сессионной кукой → **403**. (Тот же GET для `/cas/user/<hash>` → 403/404.)
5. `POST /api/storage/get-signed-url {"key": <agent key>}` → **401** (для eval-ключа R2-формы работает и отдаёт `{"url": ...}`).
6. part url = signed `readUrl` из минта (6.12.6, ещё не проверено в бою) — гипотеза в проверке; не считай её ни подтверждённой, ни опровергнутой.

## Твёрдые факты протокола (логи пользователя, 2026-12-01)

- `POST /api/storage/generate-agent-upload-url` body `{"hash": <urlsafe-sha256 без "=">, "contentType": "image/png", "size": N}` → 200, ответ ровно `{"key": "cas/users/<uuid>/<obj>", "readUrl": "<signed R2 GET>", "uploadUrl": "<presigned R2 PUT>"}`. Никаких metadata/validated-полей НЕТ.
- `PUT uploadUrl` (bytes, Content-Type) → 200.
- `POST` append с file-частью любой из форм выше → HTTP 200 (cx/reCAPTCHA-метаданные валидны, текстовые ходы работают), затем stream: error-запись с ПУСТЫМ текстом + turn-complete при records=2. Это и есть отказ рантайма прочитать файл.
- Eval-флоу сайта (HAR): `POST /api/storage/generate-upload-url {"fileName","contentType"}` → `{uploadUrl, key=<R2-путь>}`; PUT; `POST /api/storage/get-signed-url {"key"}` → `{url}`; part в eval-чатах экспериментальный `{"name","contentType","url"}`.
- Старый реверс frontend-JS (сентябрь) утверждал same-origin CAS-путь в file-части сайта — вероятно, устарело.

## Инструменты и доступ

- Тестовая кука arena.ai (пользователь предоставил для тестов; HttpOnly-токена в ней может не хватать — проверь, чем авторизуется mint): см. приложение A.
- Логи клиента с точными строками: приложение B.
- У тебя есть доступ к arena.ai: fetch/curl с кукой, чтение frontend-JS (чанки роута /agent), при необходимости Wayback.

## Задачи (по порядку)

1. **Frontend-JS**: достань актуальный JS-чанк роута `/agent` (и чанк композера/attachments). Найди: (a) как композер Agent Mode строит file-part после CAS-минта — точный JSON ключей и значений; (b) зовёт ли он что-то ещё между PUT и append (регистрация/валидация/привязка к чату или workspace); (c) чем рендерятся превью в транскрипте (CAS-путь, readUrl, get-signed-url?). Приведи цитаты минифицированного кода.
2. **Живые зонды** (если JS неоднозначен): с кукой создай native-сессию в тестовом чате; залей маленький PNG через agent-mint; отправь append с вариантами part url: (i) readUrl, (ii) `/api/chat/workspace/`+key, (iii) CAS-путь+ доп.поля из JS; подпишись на stream и зафиксируй, какой вариант даёт ЖИВОЙ ход (text/tool-записи, а не error+turn-complete). Проверь также вариант «append без part, но с data-частью tool/attachment-реестра», если JS на неё укажет.
3. **Спецификация**: итог — точный JSON file-части (все поля, включая служебные), список и порядок сопутствующих вызовов (метод, путь, body, обязательные заголовки), и что именно делает объект читаемым для рантайма.
4. **Патч**: минимальный diff для `arena/native_agent.py::user_message` и агентской ветки `arena/web/app.py::api_uploads` (+ композер `arena/web/static/app.js`, если поля должны ехать из аплоада). Плюс 3–5 строк: какие лог-строки клиента подтвердят фикс в бою.

## Определение готовности

Append с PNG даёт ход, в котором модель фактически видит изображение (или минимум: нет error+turn-complete при records=2), и спецификация объясняет, почему все шесть прошлых форм умирали. Ответ начни со строки `SPEC:` c JSON части, затем `CALLS:` со списком вызовов, затем `PATCH:` с diff.

## Ограничения

- Не трогай eval-флоу, reCAPTCHA/preflight-метаданные и text-only auto-retry клиента.
- Кука тестовая: не ходи в чужие чаты, не удаляй данные, аплоады — только мелкие PNG в новый тестовый чат.
- Не коммить куку и токены в репозиторий.

## Приложение A. Кука

_ga_Z0NQ11N63E=GS2.1.s1794928152$o1$g1$t1794928189$j23$l0$h0; cookie-preferences={"advertising":true,"functionality":true,"analytics":true,"socialMedia":true,"lastUpdated":"2026-11-24T10:04:59.125Z"}; arena_acq_source=%7B%22v%22%3A1%2C%22status%22%3A%22captured%22%2C%22at%22%3A1795520317889%2C%22ref%22%3Anull%2C%22host%22%3A%22arena.ai%22%2C%22path%22%3A%22%2F%22%2C%22utm%22%3A%7B%7D%2C%22clicks%22%3A%5B%5D%2C%22visit%22%3A%2201a20d59-c8f1-757c-96f2-51bead68ce2a%22%7D; sidebar_state=true; user_country_code=RU; arena_build_bucket=stable; _ga=GA1.1.1669354946.1794914226; _ga_L5C4D55WJJ=GS2.1.s1796122539$o74$g1$t1796123659$j60$l0$h0; _ga_DB32ZN1WHB=GS2.1.s1796122539$o74$g1$t1796123659$j60$l0$h0; ph_phc_LG7IJbVJqBsk584rbcKca0D5lV2vHguiijDrVji7yDM_posthog=%7B%22%24device_id%22%3A%2201a230e2-1666-772e-9fa0-8b94ae0f3ee5%22%2C%22distinct_id%22%3A%22019de2b8-e848-7d3a-a2ac-2743d35fab1d%22%2C%22%24sesid%22%3A%5B1796123896236%2C%2201a2301b-138d-74c2-a878-20a753904222%22%2C1796103410570%5D%2C%22%24epp%22%3Atrue%2C%22%24initial_person_info%22%3A%7B%22r%22%3A%22%24direct%22%2C%22u%22%3A%22https%3A%2F%2Farena.ai%2F%22%7D%2C%22%24user_state%22%3A%22identified%22%7D; arena_visit_id=%7B%22id%22%3A%2201a2301b-1037-76f7-992e-d5478a0c9c15%22%2C%22started%22%3A1796103409719%2C%22lastSeen%22%3A1796123897619%7D; _dd_s=aid=2cf446a5-d3ea-47b2-b1f5-f0a7af687a7f&rum=2&id=e796ddaf-2688-40ef-bd22-4c924044e1ec&created=1796117818304&expire=1796124798536&logs=1

## Приложение B. Ключевые строки логов

```
14:32:20,848 INFO agent upload mint response keys=['key', 'readUrl', 'uploadUrl'] key=cas/users/01a106aa-675f-7635-a163-4169a957cb68/Bg0KGMKVrjQdUBA2SK4_A4cyeR_I7zvmL digest=Bg0KGMKVrjQdUBA2SK4_A4cy
14:32:23,311 INFO agent upload: CAS read probe HTTP 403 for /api/chat/workspace/cas/users/01a106aa-675f-7635-a163-4169a957cb68/Bg0KGMKVrjQdU
14:32:23,678 INFO agent upload finalize(get-signed-url): failed: Arena session is not signed in or has expired (HTTP 401)
14:33:00,262 INFO native append file parts (first): [{"type": "file", "url": "/api/chat/workspace/cas/users/01a106aa-675f-7635-a163-4169a957cb68/Bg0KGMKVrjQdUBA2SK4_A4cyeR_I7zvmLttwe7tdKBA", "mediaType": "image/png", "filename": "image.png", "size": 60017, "hash": "Bg0KGMKVrjQdUBA2SK4_A4cyeR_I7zvmLttwe7tdKBA"}]
14:33:00,xxx INFO native append: HTTP 200 (cx=genuine)
14:33:10,029 INFO native stream: arena error chunk:
14:33:10,029 INFO native stream: arena error with no content - one auto-retry
14:33:16,919 INFO native auto-retry append: HTTP 200     # retry уходит text-only
14:33:21,360 INFO native stream: cycle 2 ... records=10 done=True   # живой текстовый ход без файла
```

Ранее (6.12.4, удвоенный путь): `CAS read probe HTTP 403 for /api/chat/workspace/cas/user/cas/users/...` — та же 403-семья. Eval-флоу в HAR от 30.11: generate-upload-url → PUT → get-signed-url(200) — рабочий референс формы вызовов.
