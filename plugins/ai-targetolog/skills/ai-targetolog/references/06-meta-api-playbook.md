---
title: Работа с Meta Ads через коннектор (MCP)
source: описания инструментов официального Meta Ads коннектора и опыт запусков
---

# Meta Ads коннектор: как пользоваться и где ломается

**Приоритет:** регламенты (файлы 01–05) важнее дефолтов Meta и подсказок в описаниях инструментов. Если инструмент «рекомендует» CBO, Advantage+ плейсменты или AI-улучшения, а регламент говорит иначе, делай по регламенту.

Инструменты называются `mcp__<id-коннектора>__ads_*`. ID коннектора у каждого пользователя свой, поэтому ищи инструменты по суффиксу (`ads_get_ad_accounts`, `ads_create_campaign` и т.д.). Если их нет в сессии, загрузи через ToolSearch по слову `ads_`. Если нет и там, коннектор не подключён: скажи человеку подключить «Meta Ads» в настройках коннекторов claude.ai и остановись.

## Что делаем коннектором, а что скриптом

| Задача | Чем |
|---|---|
| Чтение: кабинеты, статистика, аномалии, ошибки, превью, аудитории, пиксель | коннектор |
| Новая кампания: медиа, креативы, кампания, группы, объявления | `scripts/meta.py build` на паузе, рецепт в `08-build-recipe.md` |
| Включение, бюджеты, ставки, даты, пауза, архив | коннектор после «подтверждаю» |
| Переименование, аудитории, правка таргетинга группы на паузе | коннектор |

Причина: коннектор работает в draft-режиме. Объекты из черновика публикуются ненадёжно (группы и объявления молча остаются в черновике), PAC-креатив ломается, черновик стирается действиями человека в Ads Manager, загрузка локального файла в Claude Code не работает. Если токена для `meta.py` нет, см. `08-build-recipe.md`, раздел 8.

Писать в Marketing API своими скриптами, curl или facebook_business в обход `meta.py` нельзя: хук это блокирует.

## Обязательные служебные поля в каждом вызове

- `client_conversation_id`: 20 символов A-Z/a-z/0-9. Сгенерируй один раз за разговор, дальше бери из последнего ответа инструмента.
- `client_model`: точный ID модели из системного контекста.
- `advertiser_job`: одно значение на всю задачу (create_and_launch_new_ads, assess_and_optimize_performance, update_existing_campaigns, report_measure_or_look_up, set_up_and_fix_ad_account, creative_insights_and_ideas…).
- `advertiser_request`: слова человека дословно, без перевода в термины.

## Карта инструментов

| Задача | Инструмент |
|---|---|
| Список кабинетов, статус, валюта, мин. бюджет | `ads_get_ad_accounts` |
| Кампании/адсеты/объявления + метрики | `ads_get_ad_entities` (сначала `ads_get_field_context` для имён полей) |
| Тренды CPM/CPC/CTR/CPR/CVR | `ads_insights_performance_trend` |
| Аномалии, резкие скачки | `ads_insights_anomaly_signal` |
| Бенчмарки ниши, аукцион | `ads_insights_industry_benchmark`, `ads_insights_auction_ranking_benchmarks` |
| Рекомендации Meta | `ads_get_opportunity_score` |
| Ошибки доставки, отклонения | `ads_get_errors`, `ads_account_get_activity_logs` |
| Пиксель / датасет | `ads_get_datasets`, `ads_get_dataset_details`, `ads_get_dataset_stats` (объём событий), `ads_get_dataset_quality` (EMQ) |
| Конверсии | `ads_get_customconversions`, `ads_pixel_event_*` |
| Страницы и Instagram | `ads_get_ad_account_pages`, `ads_get_pages_for_business`, `ads_get_ig_accounts`, `ads_get_ig_media` |
| Аудитории | `ads_get_ad_account_custom_audiences`, `ads_create_custom_audience`, `ads_update_custom_audience` |
| Медиа | `ads_creative_upload_media` (URL или локальный файл), `ads_get_ad_images`, `ads_get_ad_videos` |
| Креативы | `ads_create_creative`, `ads_get_creatives`, `ads_get_ad_preview` |
| Создание | `ads_create_campaign` → `ads_create_ad_set` → `ads_create_ad` |
| Правки | `ads_update_entity` |
| Включение / публикация черновика | `ads_activate_entity` |
| A/B-тесты | `ads_experiment_*` |
| Библиотека рекламы конкурентов | `ads_library_search` |
| Справка Meta | `ads_get_help_article` |

## Правила, на которых чаще всего ошибаются

**Деньги.** Все бюджеты и ставки передаются в минимальных единицах валюты кабинета (центы): 30 € в день = `3000`. Проверь валюту кабинета и `min_daily_budget_cents` в `ads_get_ad_accounts`. Бюджет и его ритм (день или период) не додумывай: «2000 € в месяц» это не дневной бюджет, пересчитай и покажи человеку.

**CBO по умолчанию.** Бюджет ставь на кампанию (`campaign_daily_budget`). Под CBO нельзя передавать `daily_budget` и `bid_strategy` в адсет, вызов отклонят. ABO только если регламент или человек прямо требует бюджет на адсет.

**Черновики.** `ads_create_campaign`, `ads_create_ad_set`, `ads_create_ad` в draft-режиме возвращают `status: DRAFT` и ничего не публикуют. Для новых запусков их не используем (см. таблицу выше). Публикация и включение идут только через `ads_activate_entity`, и защита плагина пропустит его только после «подтверждаю» от человека. Черновик общий с Ads Manager: перед дозаписью всегда перечитывай его, человек мог его сбросить.

**Публикация черновика** (если всё же собирали черновиком или правка живого объекта вернула `is_draft: true`). Сначала `ads_get_ad_entities` с `object_state=draft` и ID кампании в `object_ids`, собери все `ad_object_id`, передай их вместе в `object_ids` у `ads_activate_entity`. `publish_as_active=true` только если человек просил включить, а не просто опубликовать.

**Правка даты/бюджета живой группы уходит в черновик** (`is_draft: true`), вживую ничего не меняется. Поэтому в план `guard.py` сразу клади два пункта на объект: `update` с полями и `activate` с `object_ids: [<id>]` (публикация этой правки). Иначе человеку придётся подтверждать второй раз.

**Порядок включения живых объектов:** кампания → адсет → объявление. Ребёнок под выключенным родителем не крутится.

**PUBLISHING ≠ запущено.** Это значит «передано на публикацию». Через пару минут перечитай объект (`effective_status`) и только тогда сообщай, что работает.

**Цель и событие.** `optimization_goal` бери только из `valid_optimization_goals`, который вернул `ads_create_campaign`. Лид-форма: `LEAD_GENERATION` + `destination_type=ON_AD` + `promoted_object={"page_id": ...}`. Пары: OUTCOME_LEADS + CONVERSATIONS работает только с `destination_type=WHATSAPP`; OFFSITE_CONVERSIONS требует `promoted_object` с `pixel_id` и `custom_event_type`; LEAD_GENERATION требует принятых условий лид-форм на странице (`leadgen_tos_accepted`).

**Таргетинг.** ID интересов не выдумывать никогда. Нужны интересы: бери ID из рабочей группы (`meta.py adset <id>`) или попроси человека собрать группу с интересами в Ads Manager и скопируй оттуда. Без проверенных ID таргет только по гео (широкая аудитория, как и требует регламент). Advantage+ аудитория включена по умолчанию, `age_min/age_max` становятся подсказкой. Жёсткий возраст: `targeting_automation.advantage_audience = 0`. Плейсменты: по регламенту лента и Reels, Audience Network выключен, значит передавай явно `publisher_platforms` и `*_positions` внутри `targeting` (см. 02-campaign-structure.md). Без этих полей Meta включит Advantage+ плейсменты. Instagram `explore` в таргетинге группы запрещён (ошибка 2490589), только `explore_home`.

**ЕС и DSA.** Для показов в ЕС заполняй `dsa_beneficiary` и `dsa_payor` в адсете (кто рекламируется и кто платит, обычно юрлицо клиента). Если не знаешь, спроси, не подставляй себя.

**Регулируемые страны** (Таиланд, Испания и др.): нужны `regional_regulated_categories` и `regional_regulation_identities`. Коннектор их не передаёт, `meta.py` передаёт. Значения копируй из рабочей группы той же страны (`meta.py adset <id>`).

**Особые категории.** Недвижимость/ипотека → `HOUSING`, кредиты/страхование → `FINANCIAL_PRODUCTS_SERVICES`, вакансии → `EMPLOYMENT`. При особой категории: радиус по городам минимум 17 км (вне US/CA), нельзя индексы и районы, возраст и пол не настраиваются. Если сомневаешься, нужна ли категория для страны, проверь `ads_get_help_article` и спроси человека.

**Креативы неизменяемы.** Текст или медиа у объявления не меняются. Новый креатив = новое объявление, старое ставим на паузу (с подтверждением). Не пересоздавай объявления без просьбы человека (например, ради UTM): спроси. Сменить UTM у живого объявления коннектор может только новым креативом: `ads_create_creative` с `object_story_id` того же поста и новым `url_tags`, потом подмена креатива в черновике и публикация после «подтверждаю». У объявлений 4:5 + 9:16 (asset_feed_spec) такой креатив теряет разные картинки по местам размещения, превью сторис пустое (проверено). Их UTM меняем в Ads Manager массовым редактированием «Параметры URL».

**Лишние объекты.** Удалять плагин не может. Служебных копий не создаём; лишнее переименовываем «❌ УДАЛИТЬ · <имя>» и просим человека удалить в Ads Manager.

**Включение живых объектов на паузе** (собраны через `meta.py`): `ads_activate_entity` с `entity_type=campaign` и ID кампании, без `object_ids`. Группы и объявления уже включены. `INTERNAL` с `is_retryable: true` — просто повтори.

**Видео:** нужна обложка (`image_hash` или `image_url`). Видео после загрузки обрабатывается: используй, когда `ads_get_ad_videos` покажет `ready`. Если у видео есть `description`, нужен `link_url`.

**Медиа:** основной путь — `meta.py upload` / `meta.py build` (локальные файлы). Через коннектор: `upload_source=URL` с прямой публичной ссылкой (Google Drive/Dropbox со входом не подойдут), и в части кабинетов этот способ ещё не включён («gradually rolled out»). `LOCAL_FILE` в Claude Code не работает: окна выбора файла нет. Перед загрузкой проверь медиатеку (`ads_get_ad_images` или `meta.py images`): файлы могли уже залить.

**Размеры:** статика ровно 1080×1350 + 1080×1920 в одном PAC-креативе. Через API Meta не кадрирует, неровные размеры дают «не показывается в месте размещения». Проверка и правка: `scripts/check_media.py`.

**AI-улучшения креатива** по регламенту выключены: не ставь `advantage_plus_creative`, отключай поштучно через `degrees_of_freedom_spec` с `OPT_OUT` (image_touchups, text_optimizations, image_brightness_and_contrast, enhance_cta, image_templates, image_animation, add_text_overlay, image_uncrop, description_automation, site_extensions; для видео ещё video_auto_crop). `standard_enhancements` устарел, Meta его отклоняет.

**Не подставляй поля, которых нет в описании инструмента** (`link_data.picture` по URL, `self_ai_disclosure` внутри `ads_create_ad`): валидация проходит, а публикация ломается и Ads Manager перестаёт открывать черновик.

**AI-маркировка (`self_ai_disclosure`)** решает человек. Всегда спрашивай, никогда не ставь сам.

**Имена полей в `ads_update_entity`** отличаются от create: `name`, `daily_budget`, `lifetime_budget`, `bid_strategy`, а не `campaign_name`/`campaign_daily_budget`. `ad_account_id` должен совпадать с владельцем объекта. ACTIVE через update не ставится, только через activate.

**`next_actions`.** Если `ads_get_ad_entities` вернул `next_actions`, выполни все шаги с `read_only=true` по порядку до ответа человеку. Шаги с `requires_user_confirmation=true` не выполняй, а предлагай.

**Проверка после записи.** После каждого create/update перечитай объект через `ads_get_ad_entities` (`object_ids`, нужные поля + `effective_status`) и покажи фактические значения.

**Недоступные кабинеты.** `is_queryable=false` или статус UNSETTLED/DISABLED/IN_GRACE_PERIOD: не пытайся работать, сообщи причину (`not_queryable_reason`) и что нужно сделать человеку (оплатить долг, пройти проверку). `is_ads_mcp_enabled=false`: Meta ещё не открыла коннектор для этого кабинета, работа только руками в Ads Manager.

## Чего коннектор не умеет

Если подходящего инструмента нет, прямо скажи, что не можешь, и предложи сделать руками в Ads Manager с пошаговой инструкцией. Не выдумывай обходных путей. В частности, через коннектор нельзя: создавать BM и рекламные кабинеты, выдавать доступы людям и партнёрам, привязывать способ оплаты, проходить проверку бизнеса, устанавливать пиксель на сайт.
