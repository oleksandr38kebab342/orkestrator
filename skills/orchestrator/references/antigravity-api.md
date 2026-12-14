# Antigravity: як влаштоване програмне керування

Розібрано 2026-12-14 на Antigravity 2.28.2 (Windows, окремий застосунок Agent Manager, `--subclient_type hub`). Це внутрішній, недокументований інтерфейс: після оновлення застосунку звір його за розділом «Якщо щось зламалося».

## Складники

| Що | Де |
|---|---|
| Застосунок | `%LOCALAPPDATA%\Programs\antigravity\Antigravity.exe` |
| Language Server | `…\antigravity\resources\bin\language_server.exe` (Go) |
| Штатний CLI | той самий бінарник: `language_server.exe agentapi <команда>`; обгортка `~/.gemini/antigravity/bin/agentapi.bat` |
| Дані | `~/.gemini/antigravity/` (розмови `conversations/<id>.db`, індекс `conversation_summaries.db`) |
| Проєкти | `~/.gemini/config/projects/<id>.json` |
| Налаштування | `~/.gemini/config/config.json` → `userSettings` |

## Підключення

Language Server запускається з `--csrf_token <токен>` у рядку запуску і слухає кілька портів на `127.0.0.1`. Потрібний порт — той, що відповідає `200` на запит нижче (у 2.28.2 він один приймає і gRPC, і JSON; інші повертають 401 або рвуть з'єднання).

```
POST http://127.0.0.1:<порт>/exa.language_server_pb.LanguageServerService/<Метод>
Content-Type: application/json
Connect-Protocol-Version: 1
x-codeium-csrf-token: <токен>

{ ...тіло у protobuf-JSON... }
```

Токен діє до перезапуску застосунку. Він локальний ключ між UI і сервером на цій машині: читати з процесу щоразу, нікуди не зберігати.

## `agentapi` (штатний шлях)

```
agentapi new-conversation [--model=flash_lite|flash|pro] [--title=…] [--profile=…] <prompt>
agentapi send-message [--title=…] <conversation_id> <content>
agentapi get-conversation-metadata <conversation_id>
```

Змінні середовища: `ANTIGRAVITY_LS_ADDRESS=127.0.0.1:<порт>`, `ANTIGRAVITY_CSRF_TOKEN`, необов'язково `ANTIGRAVITY_PROJECT_ID` (прив'язує новий чат до проєкту й папки; без неї агент працює в `~/.gemini/antigravity/scratch`). Багаторядковий і кириличний текст в аргументах передається коректно.

## Методи, які використовує `orc.py`

| Метод | Тіло | Відповідь |
|---|---|---|
| `GetDefaultProjectDir` | `{}` | перевірка зв'язку |
| `ListProjects` | `{}` | `projectIds[]` |
| `ReadProject` | `{id}` | `project{…}` |
| `CreateProject` | `{project:{id,name,projectResources:{resources:[{folderUri}]}}, backend:"BACKEND_TYPE_LOCAL"}` | `{}` |
| `DeleteProject` | `{id}` | `{}` |
| `GetCascadeTrajectorySteps` | `{cascadeId}` | `steps[]` |
| `GetAllCascadeTrajectories` | `{excludeSubtrajectories:true}` | `trajectorySummaries{id:{status,waitingSteps,…}}` (лише нещодавні) |
| `WaitForConversationFullyIdle` | `{conversationId, inactivityTimeoutSeconds, stabilizationDurationSeconds}` | `{timedOut}` |
| `HandleCascadeUserInteraction` | `{cascadeId, interaction:{trajectoryId, stepIndex, <тип>:{…}}}` | `{}` |
| `CancelCascadeInvocation` | `{cascadeId, killBackgroundTasks}` | `{}` |
| `DeleteCascadeTrajectory` | `{cascadeId}` | `{}` |
| `RetrieveUserQuotaSummary` | `{}` або `{forceRefresh:true}` | `response.groups[].buckets[]{remainingFraction, resetTime}` |

`folderUri` має вигляд `file:///d%3A/projects/my-app` (літера диска мала, двокрапка як `%3A`, не-ASCII символи у відсотковому кодуванні).

Кроки: `type` = `CORTEX_STEP_TYPE_*` (`USER_INPUT`, `PLANNER_RESPONSE`, `RUN_COMMAND`, `CODE_ACTION`, `SYSTEM_MESSAGE`, `GENERIC`), `status` = `CORTEX_STEP_STATUS_*` (`DONE`, `RUNNING`, `GENERATING`, `PENDING`, `QUEUED`, `WAITING`, `ERROR`, `CANCELED`). Текст агента лежить у `plannerResponse.response`, команди в `runCommand` (`commandLine`, `exitCode`, `combinedOutput.full`), правки файлів у `codeAction.actionResult.edit`. Крок у стані `WAITING` з полем `requestedInteraction` чекає дозволу; відповідь на `permission`: `{allow:true, scope:"PERMISSION_SCOPE_ONCE"}`.

Protobuf-JSON не друкує нульові значення: відсутнє `remainingFraction` означає 0, а не «невідомо».

## Дозволи

`userSettings` у `config.json` задає поведінку всіх чатів. У режимі без запитів («турбо») там: `autoExecutionPolicy: CASCADE_COMMANDS_AUTO_EXECUTION_EAGER`, `artifactReviewMode: ARTIFACT_REVIEW_MODE_TURBO`, `nonWorkspaceFileAccessPolicy: AGENT_SETTING_POLICY_ALLOW`. Проєкт може бути суворішим (`settings.permissionPreset: AGENT_PERMISSION_PRESET_REQUEST_REVIEW`), тоді команди чекають схвалення. Ці налаштування належать користувачу: скіл їх не змінює.

## Читання без сервера

Якщо застосунок закритий, назви, статуси й текст розмов можна прочитати з копії `conversation_summaries.db` (таблиці `conversation_summaries` і повнотекстова `conversations_fts` з полями `user_body`, `agent_body`). Оригінал не відкривати: копіювати разом із `-wal` і `-shm`.

## Якщо щось зламалося після оновлення

1. `orc.py status`. Якщо «не запущений» при відкритому застосунку — змінилася назва процесу або прапорця: `Get-CimInstance Win32_Process | ? Name -like '*language_server*' | select CommandLine`.
2. `language_server.exe agentapi --help` — чи на місці команди.
3. Метод повертає 404 або `invalid_argument` — дістань свіжі визначення з бінарника:
   `python ~/.claude/skills/reverse-engineering/scripts/protodump.py <language_server.exe> <папка> "language_server_pb|cortex_pb|project_pb"`, далі шукай потрібне повідомлення і порівнюй поля з таблицею вище.
4. Виправ `orc.py` і онови версію й дату на початку цього файлу.

Межі: автоматизуємо власний застосунок під власним акаунтом через його ж локальний інтерфейс. Не підміняємо бінарники, не чіпаємо авторизацію Google, не обходимо квоти.
