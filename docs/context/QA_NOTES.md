# QA notes

## Проверки 2.0.51

ALE-571 r1. Повторить согласованные проверки после перезапуска и сверить сохранность данных.

ALE-571 · интерактивная проверка в Chromium, модулей целевой проверки — 4.

- ALE-571 — Повторить согласованный сценарий после перезапуска.

## Проверки 2.0.50

ALE-570 r1. Повторить согласованные проверки после перезапуска и сверить сохранность данных.

ALE-570 · проверка страницы в Chrome, модулей целевой проверки — 4.

- ALE-570 — Открыть изменённый экран из меню, обновить страницу и сверить подписи.

## Проверки 2.0.49

ALE-569 r1, ALE-568 r1. Повторить согласованные проверки после перезапуска и сверить сохранность данных.

ALE-569 · интерактивная проверка в Chromium, модулей целевой проверки — 3.
ALE-568 · интерактивная проверка в Chromium, модулей целевой проверки — 9.

- ALE-569 — Открыть изменённый экран из меню, обновить страницу и сверить подписи.
- ALE-568 — Проверить расположение элементов на узком и широком экране.

## Проверки 2.0.48

ALE-567 r1. Повторить согласованные проверки после перезапуска и сверить сохранность данных.

ALE-567 · проверка страницы в Chrome, модулей целевой проверки — 1.

- ALE-567 — Открыть изменённый экран из меню, обновить страницу и сверить подписи.

## Проверки 2.0.47

ALE-566 r1. Повторить согласованные проверки после перезапуска и сверить сохранность данных.

ALE-566 · проверка страницы в Chrome, модулей целевой проверки — 2.

- ALE-566 — Открыть изменённый экран из меню, обновить страницу и сверить подписи.

## Проверки 2.0.46

ALE-565 r1. Повторить согласованные проверки после перезапуска и сверить сохранность данных.

ALE-565 · проверка страницы в Chrome, модулей целевой проверки — 1.

- ALE-565 — Открыть изменённый экран из меню, обновить страницу и сверить подписи.

## Проверки 2.0.45

ALE-564 r1. Повторить согласованные проверки после перезапуска и сверить сохранность данных.

ALE-564 · проверка страницы в Chrome, модулей целевой проверки — 2.

- ALE-564 — Открыть изменённый экран из меню, обновить страницу и сверить подписи.

## Проверки 2.0.44

ALE-561 r1, ALE-562 r1, ALE-563 r1. Повторить согласованные проверки после перезапуска и сверить сохранность данных.

ALE-561 · 0 действий в браузере, 0 модулей проверок.
ALE-562 · 0 действий в браузере, 0 модулей проверок.
ALE-563 · проверка страницы в Chrome, модулей целевой проверки — 1.

- ALE-561 — Открыть изменённый экран из меню, обновить страницу и сверить подписи.
- ALE-562 — Открыть изменённый экран из меню, обновить страницу и сверить подписи.
- ALE-563 — Открыть изменённый экран из меню, обновить страницу и сверить подписи.

## Проверки 2.0.43

ALE-559 r1, ALE-560 r1. Повторить согласованные проверки после перезапуска и сверить сохранность данных.

ALE-559 · 0 действий в браузере, 0 модулей проверок.
ALE-560 · 0 действий в браузере, 0 модулей проверок.

## Проверки 2.0.42

ALE-554 r1, ALE-558 r1. Повторить согласованные проверки после перезапуска и сверить сохранность данных.

ALE-554 · 0 действий в браузере, 0 модулей проверок.
ALE-558 · 0 действий в браузере, 0 модулей проверок.

## Проверки 2.0.41

ALE-549 r1, ALE-551 r1, ALE-553 r1. Повторить согласованные проверки после перезапуска и сверить сохранность данных. Открыть «О программе». Проверить «Режим работы», отсутствие строки Commit, подпись «Разработка проекта» и неизменность имён.

## ALE-510: настоящий Windows file picker при Owner handoff

- Playwright `filechooser` interception подавляет нативный OS dialog. Перехваченное событие и `setFiles` не подтверждают, что Owner увидит окно «Открытие»; нельзя оставлять такой browser client подключённым к Owner Edge.
- Проверять тот же Owner profile: trusted Windows mouse/keyboard input, отдельное OS-окно `#32770`, затем выбранное имя и trusted `change`. Перед handoff отключить клиентов автоматизации; при необходимости перезапустить тот же profile. Финальный Edge запускать без remote debugging, сохраняя профиль.
- Feature scheduled task должен работать без `ExecutionTimeLimit` (PT0S), чтобы дочерние runtime/Edge оставались доступны для Owner review.
- Геометрия export: сравнивать нижние границы select/input/button; у `.edit-form label` есть общий `margin-bottom:12px`, его необходимо обнулить в export grid.

## Роль Hermes

Hermes — основной тестировщик проекта. Hermes QA подтверждает качество перед релизом и фиксирует PASS/FAIL по пользовательским сценариям.

Без Hermes QA PASS релиз не публиковать.

## Стандартный preflight

Перед задачей:

```sh
cd ~/Projects/Fedorinov_Rewards/Fedorinov_rewards
git status --short
git log --oneline -10
```

Если working tree грязный и задача не про уже сделанные изменения, остановиться.

## Dev data root

Для локального QA использовать:

```text
/Users/hermes/LocalData/FedorinovRewards/Rewards
```

Не трогать:

```text
/Users/hermes/Desktop/Rewards
```

## Baseline counts

Ожидаемые counts после clean QA:

```text
person: 108
rewards: 350
mark: 146
guide: 18
guide_lev_0: 4
guide_lev_1: 11
guide_lev_2: 20
guide_lev_3: 280
guide_lev_4: 143
```

Проверка:

```sh
REWARDS_DATA_DIR=/Users/hermes/LocalData/FedorinovRewards/Rewards python3 scripts/inspect_local_data.py
```

## Media baseline

Ожидаемый media baseline:

```text
total: 958
existing: 950
missing: 8
```

Проверка:

```sh
REWARDS_DATA_DIR=/Users/hermes/LocalData/FedorinovRewards/Rewards python3 scripts/check_media_links.py
```

8 missing media paths — известные старые отсутствующие ссылки. Они не должны внезапно расти из-за изменений приложения.

## Правила QA

- Работать только с dev data root.
- QA-записи после smoke удалять.
- Counts после write-smoke должны возвращаться к baseline.
- Физические фото не удалять автоматически.
- Отвязка фото очищает поле в базе, но не удаляет файл.
- Generated PDF, archives, updates и logs остаются ignored.
- Real updater apply не запускать без отдельного разрешения.
- Git status после проверки должен быть clean или содержать только ожидаемые изменения задачи.

## Типовые проверки

Минимум для большинства задач:

```sh
REWARDS_DATA_DIR=/Users/hermes/LocalData/FedorinovRewards/Rewards python3 scripts/inspect_local_data.py
REWARDS_DATA_DIR=/Users/hermes/LocalData/FedorinovRewards/Rewards python3 scripts/check_media_links.py
.venv/bin/python -m compileall backend/app tests scripts
.venv/bin/python -m unittest discover tests
git diff --check
```

Smoke backend:

```sh
WRITE_MODE=true READ_ONLY=false REWARDS_DATA_DIR=/Users/hermes/LocalData/FedorinovRewards/Rewards scripts/run_dev.sh
```

Если порт 8080 занят:

```sh
APP_PORT=18080 WRITE_MODE=true READ_ONLY=false REWARDS_DATA_DIR=/Users/hermes/LocalData/FedorinovRewards/Rewards scripts/run_dev.sh
```

## Known limitations

- Clipboard paste зависит от браузера и secure context.
- 8 старых missing media paths допустимы как baseline.
- Generated PDF/archives/logs ignored и не должны попадать в Git.
- Автоматический restart после update отложен.
- Read-only/write-mode как пользовательские режимы позже нужно убрать из интерфейса.

## v2.0.1 QA

- Legacy compatibility baseline: public tag `v0.1.14`, commit `53bb35579aeb8a0c26a38c04019de7f7df36645a`.
- Public v2.0.0 ZIP under the legacy updater: expected `forbidden file type` before backup/install.
- Candidate v2.0.1 ZIP: 107 entries, 0 binary image entries, 6 byte-identical UI-assets embedded in packaged CSS.
- Legacy retry E2E on temp install/data/media: v2.0.0 failure -> fresh v2.0.1 metadata/download -> backup -> install -> restarted-process version check -> rollback: PASS.
- Temp DB/photos/documents SHA before/after: unchanged.
- Focused tests: 56 PASS.
- Full suite: 390 PASS; only pre-existing ResourceWarning diagnostics were emitted.
- Package safety, compileall and `git diff --check`: PASS.
- Packaged browser smoke: PASS at 1366x768, 1440x900 and 1920x1080; 6 embedded assets rendered, no HTTP/console errors or horizontal overflow.
- Data baseline: person 108, rewards 351, mark 146, guide 18; levels 4/11/20/280/143.
- Media baseline: total 961, existing 950, missing 11.
- Real DB/media SHA and fingerprint are checked before and after publication; release workflow does not write to real data.

## v2.0.0 QA

- Owner manual QA нового visual redesign на `main`: PASS.
- Unit tests: 377 PASS.
- Browser smoke: PASS на 1366×768, 1440×900 и 1920×1080.
- Temp-only photo upload/replace/clear для persons 77 и 106: PASS.
- Data baseline: person 108, rewards 351, mark 146, guide 18; levels 4/11/20/280/143.
- Media baseline: total 961, existing 950, missing 11.
- Две ранее существовавшие `person_media` записи person 50 ссылаются на существующего person и не изменялись.
- Реальные DB, фотографии и документы не менялись.

## v0.1.14 QA

- Owner manual QA: PASS.
- Unit tests: 346 PASS.
- Data baseline: person 108, rewards 350, mark 146.
- Media audit на release preflight: total 960, existing 950, missing 10. Две дополнительные отсутствующие ссылки справочника уже были в real DB; релизный проход их не создавал и данные не менял.
- Browser smoke на read-only real DB: PASS; write-smoke выполнялся только на temp DB в ALE-245.
- Реальные данные и фото не менялись.

## v0.1.13 QA

- Owner manual QA перед релизом: PASS ("протестировал, всё хорошо").
- Unit tests: 327 PASS.
- Data baseline: person 108, rewards 350, mark 146.
- Media baseline: total 958, existing 950, missing 8.
- Direct route smoke: PASS.
- Platform note: локальный bind dev-server из Codex sandbox был заблокирован лимитом эскалаций, поэтому автоматический route smoke выполнен in-process; owner manual QA в Chrome на Mac покрывает браузерную часть.
- Реальные данные и фото не менялись.

## ALE-524 — фото: просмотр и placeholder (04.11.2026)

- «Показать все фото»: `/persons/{id}/photos`, `person_photos.html`,
  `person_gallery.js`. Источники — `person_photo_items` и прежний обход только
  каталога выбранного кавалера; каждый кандидат проходит штатный `resolve_media`.
  Fallback/пустые/неразрешённые paths не становятся tiles; подпись скрывается вместе
  с изображением. Для нулевой галереи — «Фотографии отсутствуют».
- Галерея использует opt-in `/media?...&required=true`: отсутствующий файл даёт404,
  обычный `/media` сохраняет прежний fallback. Loading/5xx/network/decode failure
  дают retry, не ложное отсутствие. Валидные соседние изображения сохраняются,
  скрытые недоступные tiles исключаются из lightbox; порядок/zoom сохранены.
- Причина «Нет фото» поверх draft preview: CSS `display:flex` перекрывал `hidden`.
  Scoped photo CSS теперь уважает существующее переключение `hidden`; пустые
  редакторские слоты и кнопки добавления сохранены для person/reward/mark.
- `photo_updates.js` уведомляет уже открытую галерею после подтверждённой мутации
  (также через BroadcastChannel), до очистки toast-маркеров. Канал закрывается на
  pagehide и восстанавливается на pageshow; polling нет. File upload сохраняет
  прежний redirect после успеха, при неопределённом/ошибочном ответе сохраняет
  прежнюю ячейку и показывает retry instruction, без автоматического повторного POST.
- Focused TEMP:22 tests (gallery, resolver/path guards, photo editor). Browser:
  0/partial/all,404/503/loading/retry, valid neighbor, zoom, narrow viewport,
  filechooser upload/replace/cancel/failure, gallery live update без reload,
  draft person/reward preview/clear/error/crop/save/reload/view-all.
  Прежние47 checks и3489 flow не повторялись; storage/schema/import guards не менялись.
