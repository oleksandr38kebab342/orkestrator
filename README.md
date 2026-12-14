# orkestrator

Скіл для [Claude Code](https://claude.com/claude-code), який робить Claude старшим над командою виконавців. Рутинну розробку Claude віддає іншим агентам з їхніми власними лімітами — Antigravity, Codex, DeepSeek Harness — а сам планує, перевіряє результат і зливає зміни.

На свій проєкт і чат Claude створює у виконавця такі самі, зберігає ID чатів і далі працює з ними як із субагентами: дає задачу, чекає, схвалює запити на дозвіл, забирає звіт, шле правки в той самий чат.

## Що всередині

| Шлях | Що це |
|---|---|
| `skills/orchestrator/` | головний скіл: правила для Claude (`SKILL.md`) і скрипт `scripts/orc.py` |
| `skills/reverse-engineering/` | методика розбору програм без вихідного коду і `protodump.py`, який дістає protobuf-схеми з бінарника |
| `agents/` | чотири субагенти Claude: `researcher`, `reverse-engineer`, `developer`, `reviewer` |

## Вимоги

- **Windows.** Пошук процесів, шляхи встановлення й завершення процесів написані під неї.
- **Python 3** (лише стандартна бібліотека) і Claude Code.
- Хоча б один зовнішній виконавець:

| Виконавець | Що потрібно | Стан |
|---|---|---|
| Antigravity | встановлений і запущений застосунок, вхід у свій акаунт | перевірено на 2.28.2 |
| Codex | `npm i -g @openai/codex`, потім `codex login` | перевірено на CLI 0.177.4 |
| DeepSeek Harness | встановлений застосунок і змінна середовища `DEEPSEEK_API_KEY` | формат подій перевірено, повний прогін із ключем — ні |

## Встановлення

```powershell
git clone https://github.com/oleksandr38kebab342/orkestrator.git
cd orkestrator
New-Item -ItemType Directory -Force "$env:USERPROFILE\.claude\skills", "$env:USERPROFILE\.claude\agents" | Out-Null
Copy-Item -Recurse -Force skills\* "$env:USERPROFILE\.claude\skills\"
Copy-Item -Force agents\* "$env:USERPROFILE\.claude\agents\"
```

Скіли й субагенти підхопляться в наступній сесії Claude Code. Перевірка:

```powershell
python "$env:USERPROFILE\.claude\skills\orchestrator\scripts\orc.py" status
```

## Як користуватися

Скажи Claude звичайними словами: «розподіли це між агентами», «віддай в Antigravity», «використай ліміти Codex». Далі він сам викликає скрипт:

```
orc.py status                                  # хто доступний і скільки лімітів лишилось
orc.py mirror                                  # проєкт в Antigravity для поточної папки
orc.py dispatch --title "…" --task <ім'я> --prompt-file brief.md --wait
orc.py result <ім'я>                           # звіт, команди, змінені файли
orc.py send <ім'я> --prompt "<правки>" --wait  # доопрацювання в тому самому чаті
orc.py approve <ім'я>                          # схвалити запит виконавця
orc.py list | cancel <ім'я> | delete <ім'я>
```

Виконавця обирає `--backend auto`: спершу Antigravity, потім Codex, якщо в Antigravity лишилось менше 10% ліміту. DeepSeek береться лише з явним прапорцем `--allow-deepseek`. Повний опис правил — у [skills/orchestrator/SKILL.md](skills/orchestrator/SKILL.md).

## Звідки `status` бере ліміти

| Блок у `status` | Джерело |
|---|---|
| `antigravity` | локальний сервер самого Antigravity |
| `codex` | штатний `codex app-server`, метод `account/rateLimits/read` |
| `claude` | **окремий скіл `autoresume`**, якого в цьому репозиторії немає |

Ліміти Claude скрипт сам не рахує. Він викликає `~/.claude/skills/autoresume/scripts/autoresume.py status` і очікує JSON виду `{"limits": {"rows": [{"name", "pct", "resets_in"}]}}`. Якщо скіла `autoresume` немає, блок `claude.limits` буде `null`, а все інше працює як завжди; власні ліміти тоді видно в Claude Code через `/usage`.

## Де лежать дані

Скрипт створює в кожному проєкті папку `.orchestra/`: реєстр `sessions.json` з ID чатів, тексти задач і журнали запусків. Усередину він кладе `.gitignore`, який ховає всю папку, тож у репозиторій проєкту вона не потрапить.

Токен локального сервера Antigravity скрипт щоразу читає з рядка запуску процесу і тримає лише в пам'яті. Ключі й токени він нікуди не записує.

## Обмеження

- **Antigravity керується частково через внутрішній інтерфейс.** Чат створюється штатною командою `agentapi`, а очікування, читання результату, схвалення і квота йдуть через недокументований локальний API. Після оновлення застосунку це може зламатися; що робити тоді, описано в [references/antigravity-api.md](skills/orchestrator/references/antigravity-api.md). Чи дозволяють таку автоматизацію умови Google, вирішуй сам.
- **Скіл автоматизує лише власні застосунки під власним акаунтом.** Він не обходить ліміти й авторизацію і не підміняє бінарники.
- **Codex не питає дозволів у Claude.** Його запити розглядає вбудований авто-рецензент у пісочниці `workspace-write`, тож `approve` для нього не діє.
- **DeepSeek Harness у фоновому режимі приймає лише API-ключ.** Вхід акаунтом виробник там вимкнув.
- Не перевірено наживо: автозапуск закритого Antigravity (`--launch`) і схвалення запитів, відмінних від запиту на команду.
- Тексти скіла й повідомлення скрипта — українською.

## Ліцензія

[MIT](LICENSE)
